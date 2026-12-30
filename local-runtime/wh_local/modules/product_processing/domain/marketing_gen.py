"""营销图生成 v2（clean-room 重写）。

旧方案的问题不是代码写得丑，是「一次生成就定稿」——模型方差极大，
一张图的成败靠运气。v2 只做三件事：

1. **短提示词**：只写场景/光/构图，产品交给参考图（长合同反而分散模型注意力）。
2. **多候选**：每个块一次生成 3 张候选。
3. **视觉择优**：豆包逐个打分（产品一致性 / 构图干净 / 无文字杂物），取最高分；
   打分失败就取第一张（不阻断）。

排版层（文字/标签/圆圈/卡片）保持确定性绘制——那部分从来不是短板。
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Callable, Sequence

CANDIDATE_COUNT = 3

# 历史通用版式保留更多环境空间。单品精选模板单独定义主体尺寸与留白。
_SMALL_PRODUCT = (
    "the product sits centred and small, occupying only the middle 50% of the frame "
    "height, wide empty background space above, below and on both sides"
)

# 商品展示图里商品必须是「空的」：参考图里装在商品内部的东西（衣服、道具）是拍摄
# 时的陈列物，不是商品的一部分，不能跟着一起画出来。使用场景图除外——那正是展示
# 「装东西」的用途，保留内容物才对。「使用场景图」（infographic_details，历史 key）
# 是生活场景照，同样保留内容物。
_SCENE_TEMPLATES = {"use_cases", "action_proof", "infographic_details"}
_CUTTING_ACTION = (
    "Show one complete pair of scissors actively cutting {material}, photographed from above "
    "and slightly to the side. Show a short cut leading from the material's edge to the blades, "
    "with the cut edges visibly separated. Keep both handles and blade tips in frame."
)
_CUTTING_MATERIALS = (
    (
        r"裁缝剪|裁布剪|布剪|服装裁剪|\b(?:tailor(?:ing|'s)?|dressmak(?:er(?:'s)?|ing)|fabric|"
        r"sewing|textile)[ -](?:scissors|shears)\b|\b(?:scissors|shears) for (?:fabric|sewing|dressmaking)\b",
        "a piece of fabric",
    ),
    (
        r"修枝剪|枝剪|园艺剪|\b(?:pruners|secateurs|(?:pruning|garden)[ -]shears)\b",
        "a plant stem or a small branch within the tool's cutting capacity",
    ),
    (r"理发剪|美发剪|\b(?:hair|barber|hairdressing)[ -](?:scissors|shears)\b", "a small section of hair"),
    (r"厨房剪|厨用剪|\b(?:kitchen|poultry)[ -](?:scissors|shears)\b", "food appropriate to this exact model"),
    (r"剪纸剪|纸剪|\bpaper[ -](?:scissors|shears)\b", "a sheet of paper"),
)
_BRIMLESS_HAT = re.compile(r"无帽檐|无檐|\b(?:brimless|no brim|without a brim)\b", re.I)
_SHADE_ACTION = (
    "Wear the brimmed sun hat outdoors in direct daylight, with its brim visibly casting shade "
    "across the wearer's temple or upper cheek. Use a side view with the head turned away and "
    "both hands below the frame, so the full brim and its shadow boundary are visible together."
)
_PRODUCT_USAGE_ACTIONS = (
    (
        re.compile(
            r"手提包|托特包|单肩包|斜挎包|腋下包|通勤包|女包|\b(?:totes?|purses?|handbags?|"
            r"(?:shoulder|crossbody|hobo|commuter)[ -]bags?)\b",
            re.I,
        ),
        "Show one of two independently sufficient uses in an everyday setting. "
        "A: A person visibly puts an everyday item into the bag or takes it out. "
        "The bag may rest on a table or lap and the item must be partly inside the opening. "
        "B: A person wears the bag in an everyday scene with the shoulder strap actually carrying "
        "the bag on the shoulder or across the body; the bag hangs beside the torso at its real carry length. "
        "Either A or B alone is sufficient. Show the full bag, strap, hardware and attached "
        "charms. A stationary person holding the bag up for display is not sufficient."
    ),
    (
        re.compile(
            r"棒球帽|鸭舌帽|遮阳帽|防晒帽|太阳帽|网球帽|高尔夫帽|"
            r"\b(?:sun[ -](?:visors?|hats?|caps?)|(?:baseball|golf|tennis|trucker)[ -]caps?)\b",
            re.I,
        ),
        _SHADE_ACTION,
    ),
    (
        re.compile(
            r"剪刀|剪子|裁缝剪|裁布剪|布剪|枝剪|园艺剪|理发剪|美发剪|厨房剪|厨用剪|纸剪|"
            r"\b(?:scissors|shears|secateurs|pruners)\b",
            re.I,
        ),
        _CUTTING_ACTION,
    ),
    (
        re.compile(r"雨衣|雨披|雨斗篷|\b(?:rain[ -]?(?:coats?|jackets?|ponchos?)|waterproof ponchos?)\b", re.I),
        "Wear the raincoat outdoors in falling rain. Show rain streaks or drops and "
        "water beading or running off the actual raincoat.",
    ),
    (
        re.compile(
            r"假发(?!套支架|支架|架|梳|胶|网)|"
            r"\b(?:wigs?|hairpieces?)\b(?![ -]+(?:stands?|caps?|glue|brushes|holders?))",
            re.I,
        ),
        "Show a salon fitting from behind, with the face fully outside the view or turned away. "
        "A stylist's hand visibly separates or smooths one lock at shoulder level, away from the face. "
        "Keep the wig visible from crown to ends, with its original length, waves and hair color. "
        "Use a direct camera view without mirrors, and keep the hairline and anatomy natural.",
    ),
    (re.compile(r"保温杯|水壶|水杯|咖啡杯|马克杯|\b(?:travel mugs?|mugs?|water bottles?|tumblers?|thermos(?:es)?)\b", re.I),
     "Show a drink being poured through the actual opening, or show the drinker using the real spout or rim. Keep the liquid path and the product visible."),
    (re.compile(r"收纳箱|收纳盒|储物篮|整理盒|\b(?:storage bins?|storage boxes?|drawer organizers?|storage baskets?)\b", re.I),
     "Show everyday items visibly being put into or retrieved from the actual compartments, or show the compartments separating and organizing them in place."),
    (re.compile(r"扫把|拖把|清洁刷|刮水器|\b(?:mops?|brooms?|scrub brushes?|squeegees?)\b", re.I),
     "Show the actual cleaning edge contacting the real surface, with a visible cleaned strip, moved debris or displaced water appropriate to the tool."),
    (re.compile(r"台灯|阅读灯|夜灯|\b(?:desk lamps?|reading lights?|night lights?|table lamps?)\b", re.I),
     "Show the lamp switched on and visibly illuminating a page, desk surface or walkway, with the lit area and the light source both in frame."),
    (re.compile(r"充电线|充电器|移动电源|\b(?:charging cables?|phone chargers?|wall chargers?|power banks?)\b", re.I),
     "Show the actual connector visibly plugged into a compatible device in its ordinary charging position. Keep the connector and device visible; avoid fabricated screens or performance claims."),
    (re.compile(r"擀面杖|\brolling pins?\b", re.I),
     "Show the roller contacting and flattening dough, with the tool and the flattened dough visible together."),
    (re.compile(r"锅铲|硅胶铲|\b(?:spatulas?|turners?)\b", re.I),
     "Show the actual utensil sliding under or lifting food from a pan, with the working end and its contact with the food visible."),
    (re.compile(r"鞋架|\bshoe racks?\b", re.I),
     "Show shoes supported on the rack's actual tiers in an entryway, with the tier structure and the clear floor space visible."),
    (re.compile(r"靠垫|坐垫|地垫|\b(?:seat cushions?|doormats?|floor mats?)\b", re.I),
     "Show the item installed in its intended place and visibly supporting a seated person or receiving a footstep as appropriate to the actual product. Keep its position and contact visible."),
)
_DEFAULT_USAGE_ACTION = (
    "Choose one everyday use supported by the exact reference product and its stated purpose. "
    "For a handheld tool, frame its working end in contact with the material; for a wearable, "
    "show it worn as intended while performing its ordinary activity; for an installed or passive "
    "product, show what it visibly holds, supports, protects, organizes, or illuminates. "
    "Pick just one suitable interaction or working state and make its immediate effect visible in "
    "the same frame. Do not invent attachments, capabilities, or performance claims."
)


def product_usage_action(title: str, subject: str = "", category: str = "") -> str:
    """按商品身份选择一条画面上可以验收的动作。"""
    identities = [str(value or "") for value in (title, subject, category)]
    for text in identities:
        matches = [
            (match.start(), action)
            for pattern, action in _PRODUCT_USAGE_ACTIONS
            if (match := pattern.search(text))
        ]
        if matches:
            action = min(matches)[1]
            if action == _SHADE_ACTION and any(_BRIMLESS_HAT.search(value) for value in identities):
                return _DEFAULT_USAGE_ACTION
            if action == _CUTTING_ACTION:
                material = next(
                    (
                        material
                        for identity in identities
                        for pattern, material in _CUTTING_MATERIALS
                        if re.search(pattern, identity, re.I)
                    ),
                    "material appropriate to the exact model and its stated purpose",
                )
                return action.format(material=material)
            return action
    return _DEFAULT_USAGE_ACTION


def marketing_usage_action(
    template: str, title: str, subject: str = "", category: str = "", *, set_mode: bool = False,
) -> str:
    if set_mode or template not in _SCENE_TEMPLATES:
        return ""
    return product_usage_action(title, subject, category)


def append_usage_action(prompt: str, action: str) -> str:
    if not action:
        return prompt
    return (
        f"{prompt.rstrip()}\n\nOPTIONAL REAL-USE COMPOSITION PREFERENCE: {action} "
        "Use this interaction only when it can be shown naturally while keeping the exact product "
        "large, complete and unobscured. A clean static product photo is acceptable; do not add "
        "people, props or interactions that risk changing or hiding the product."
    )


def usage_action_qc_rule(action: str) -> str:
    if not action:
        return ""
    return (
        f"\nOptional preferred use evidence in the main photo: {action} "
        "This action is a composition preference, not a pass/fail requirement. Do not reject or "
        "lower a candidate solely because the action is absent; a clean, complete product photo "
        "with no visible action may pass. If the action is visible, treat it as a positive tie-breaker. "
        "Still reject a product that is obscured, structurally wrong, unsafe, or not fully visible.\n"
    )


_EMPTY_PRODUCT = (
    "The product is empty: anything stored inside it in the reference photos is a prop, "
    "not part of the product, leave the inside empty."
)

_COMPOSITIONS: dict[str, str] = {
    "headline_hero": (
        "Square isolated full-product clean studio photograph of the exact product in the reference images. "
        "Use a seamless clean backdrop, generous all-side space. No added text, room, furniture, window, "
        "props or blurred environment."
    ),
    "action_proof": (
        "Square macro photo of the exact product in the reference images, working end in sharp "
        "focus in the lower right 55% of the frame, the upper-left 45% is empty seamless "
        "backdrop. Bright soft studio lighting."
    ),
    "icon_grid": (
        "Square product photo of the exact product in the reference images, full product large and clearly visible, "
        "with clear uncluttered space only along the lower edge for a compact caption band. "
        "Bright soft even lighting, natural contact shadow."
    ),
    "material_strip": (
        "Square product photo of the exact product in the reference images, large and clearly visible, "
        "with a simple uncluttered background. Bright soft key light, natural contact shadow."
    ),
    "use_cases": (
        "Square product photo of the exact product in the reference images, large and clearly visible "
        "in the real use environment. Bright soft even lighting, natural contact shadow."
    ),
    "side_rail": (
        "Square product photo of the exact product in the reference images, large and clearly visible, "
        "with clean negative space on one side for a short benefit rail. "
        "Bright soft even lighting, natural contact shadow."
    ),
    "callout_ring": (
        "Square hero photo of the exact product in the reference images, full product large and clearly visible, "
        "with a clean soft gradient backdrop. Bright even studio lighting."
    ),
    "feature_strip": (
        "Square hero photo of the exact product in the reference images, full product large and clearly visible. "
        "Bright soft key light, natural contact shadow."
    ),
    "feature_cards": (
        "Square studio product photo of the exact product in the reference images, full product cleanly framed "
        "and fully visible. Detail locators are added later and must not cover key product structure. "
        "Bright soft studio lighting with a delicate rim light, soft gradient backdrop."
    ),
    "material_macro": (
        "Extreme macro close-up photograph of the exact product in the reference images, "
        "filling the frame with its real material and craftsmanship: visible surface texture, "
        "edges, seams, joints, fasteners and finish. The first reference images are real "
        "close-up samples cut from the original listing photos; reproduce that same material, "
        "colour, texture and workmanship without inventing different materials or patterns. "
        "Directional studio light rakes across the surface with crisp specular highlights, "
        "rich micro-contrast and shallow depth of field, premium editorial product photography. "
        "No added text, labels, logos or watermarks."
    ),
    # 信息图 A：完整商品照片由本地按 scene / studio / stack 三结构排版。
    "infographic_hero": (
        "Square studio product photo of the exact product in the reference images, the whole product "
        "centred, large and complete. Clean pale neutral seamless studio background, gentle contact "
        "shadow, soft even studio light, natural colour, crisp realistic materials. "
        "The product will be tightly cropped and placed on the right during local composition; "
        "do not reserve copy areas or shrink the product. No props or added text."
    ),
    # 使用场景图（历史 key）：满幅生活场景，商品是焦点；人物可出镜、优先不露脸。
    "infographic_details": (
        "Square editorial photograph of the exact product in the reference images in a believable everyday setting. "
        "Keep the complete product as the clear focal point, with deliberate subject scale, useful foreground and believable "
        "background depth. Cinematic natural light, warm colour grading, creamy shallow depth of field, "
        "gentle vignette, realistic materials, editorial magazine quality."
    ),
    # 白底主图：角度/朝向按尺寸画布需要固定——正立、正面、全身入画、四周留白。
    "white_main": (
        "Square studio product photo of the exact product in the reference images, standing "
        "upright and centred, straight-on front view with no perspective tilt, the whole product "
        "visible with even margin on every side, seamless pure white background, soft shadowless "
        "even lighting, no props, no reflections, no people, no models, no mannequins and no body "
        "parts or skin."
    ),
}

_INFOGRAPHIC_HERO_COMPOSITIONS = {
    "scene": (
        "One continuous 4:3 landscape product photograph on a natural tabletop in soft window light. "
        "Place the exact product from the references entirely in the right half, centered near 74% "
        "of the image width, with every part visible and breathing room at the edges. Keep the product "
        "sharp, true to shape and materials, with a grounded contact shadow. Reserve the left 43% for "
        "local text: extend the very same wall and tabletop across it in soft focus, with quiet, pale, "
        "low-detail surfaces. No props on the left, added text, photo frame, seam, inset or collage."
    ),
    "studio": _COMPOSITIONS["infographic_hero"],
    "stack": (
        "Square studio product photo of the exact product in the reference images, the whole product "
        "centred, large and complete on a clean pale neutral seamless studio background. Soft even "
        "light, natural colour, crisp realistic materials and a gentle contact shadow. The headline "
        "will be placed above the product during local composition; do not reserve headline space "
        "or shrink the product. No props or added text."
    ),
}

# 使用场景图按用户选择覆盖背景风格。
_INFOGRAPHIC_COMPOSITIONS_STYLES: dict[str, dict[str, str]] = {
    "bright": {
        "infographic_details": (
            "Square lifestyle photograph of the exact product in the reference images, the "
            "complete product is the focal point in a bright airy everyday scene with soft natural window "
            "light, with natural product placement; luminous clean colour grading, creamy shallow depth "
            "of field, gentle vignette, strong subject separation, realistic materials, "
            "editorial magazine quality."
        ),
    },
    "white": {
        "infographic_details": (
            "Square lifestyle photograph of the exact product in the reference images, the "
            "complete product is the focal point in a clean minimal everyday scene with pale neutral "
            "surroundings and soft high-key light, with natural product placement; airy muted colour "
            "grading, shallow depth of field, gentle vignette, realistic materials."
        ),
    },
    "lifestyle": {
        "infographic_details": (
            "Square lifestyle photograph of the exact product in the reference images, the "
            "complete product is the focal point in a warm believable home or outdoor scene with golden "
            "natural daylight, with natural product placement; cinematic warm colour grading, creamy "
            "shallow depth of field, gentle vignette, realistic materials."
        ),
    },
}

# 精选处理全局人物口径（用户确认，2026-12-02）：「可以出现人，尽量不要露脸；
# 正面图可以用口罩/墨镜/围巾/帽檐等生活物品把脸挡住」。白底主图（平台主图、
# 抠图用途）与套装模式仍走 _MEDIA_RULES_PRODUCT_ONLY 禁人物。
from .text_policy import KEEP_ON_PRODUCT, NO_ADDED_TEXT, REMOVE_RETAIL  # noqa: PLC0415

_TAG_STRIP_RULE = f"{KEEP_ON_PRODUCT}. {REMOVE_RETAIL}. "
_MARKINGS_RULE = (
    f"{KEEP_ON_PRODUCT}. Preserve clearly visible physical product markings. Judge at normal "
    "listing display size: tolerate small engraved, printed or embossed markings that are blurred, "
    "low-resolution, partially illegible, slightly simplified, mis-rendered or omitted at small "
    "display scale, including tiny size or model numbers, without failing an otherwise faithful "
    "product. Fail only when a prominent clearly legible brand or model text is replaced by "
    "different legible text, when product lettering is grossly garbled, or when added advertising "
    "text, captions, watermarks or invented logos appear. Physical product text must never be erased "
    "to pass a text gate. The hard gate for added Chinese text is separate from physical product markings."
)

MEDIA_RULES = (
    "Reproduce the product exactly: same shape, parts, colours and markings. Never "
    "redesign or merge parts. No ADDED text, no invented logos, no extra objects: the only text "
    "allowed is what is physically printed, embossed or engraved on the real product in the "
    "reference, reproduced exactly where it sits. "
    + _TAG_STRIP_RULE
    + "Remove stickers and "
    "flame graphics from the reference. A person may wear or use the product. Cast a White or "
    "Black adult for the US market. Keep the face out of view or cover it with a mask, "
    "sunglasses, a scarf or a hat brim. An obscured face is allowed; no visible recognizable "
    "face. Keep the product the focal point. Photorealistic."
)

# 纯商品口径：白底主图与套装模式专用（见上方注释）。
_MEDIA_RULES_PRODUCT_ONLY = (
    "Reproduce the product exactly: same shape, parts, colours and markings. Never "
    "redesign or merge parts. No ADDED text, no invented logos, no hands, no extra objects: the only "
    "text allowed is what is physically printed on the real product in the reference. "
    + _TAG_STRIP_RULE
    + "Remove "
    "stickers and flame graphics from the reference. No people, no models, no mannequins "
    "and no body parts or skin anywhere in the frame — show the product alone. Photorealistic."
)

# 主图裁切是全链路的通病：模型倾向把长条工具画满画面，上下端被切掉后排版层
# 无论怎么裁都救不回来（白底主图明确写了「全身入画」就很少出问题）。
# 所有版式统一追加一条硬约束，要求整件商品完整入画并留边。
_FRAME_FIT = (
    "The entire product must be fully inside the frame with at least 8% empty background "
    "on every side; never crop it. Full-product photo, not a close-up."
)

# 场景图不套「商品四周 8% 空背景」：人佩戴时商品周围是身体/头发，只保商品完整。
_SCENE_FRAME_FIT = "The product must be fully visible and never cropped."

# 有结构骨架时，构图完全由骨架决定，不再叠加模板自带的「居中 50%」等描述——
# 两段构图要求互相矛盾时，模型只会取折中，预留区就白留了。
_SKELETON_BASE = "Square product photo of the exact product in the reference images."

# 所有品类都用促销排版：暗色、低干扰背景，给大标题和彩色标签让位；轮廓光按品类变化，
# 不再固定「橙色轮廓光」。
_PROMO_RIM: dict[str, str] = {
    "hand_tools": "warm amber rim light",
    "auto_accessories": "warm amber rim light",
    "garden_tools": "soft natural daylight rim",
    "sports_outdoor": "cool blue rim light",
    "home_kitchen": "warm window-light rim",
    "apparel_accessories": "soft warm rim light",
    "beauty_tools": "soft rose rim light",
    "passive_tech": "cool cyan rim light",
    "office_stationery": "clean cool rim light",
    "pet_supplies": "soft neutral rim light",
    "adult_games": "low warm rim light",
}


# 材质物理段：按品类选一句（借鉴 AI 处理四宫格合同的 MATERIALS & PHYSICS 层）。
# 目的：让模型按真实材料的物理表现渲染，而不是套一层「AI 塑料感」。
_MATERIAL_RULES: dict[str, str] = {
    "hand_tools": (
        "steel must read as steel: anisotropic streaks on brushed faces, a sharp shaped "
        "environmental highlight on polished bevels, a dark-to-bright gradient across each chamfer; "
        "rubber grips show mould seams and a matte micro-texture"
    ),
    "auto_accessories": (
        "moulded plastic shows a fine matte grain with a crisp parting line; chrome has a mirror "
        "reflection with a shaped highlight; rubber seals read soft with micro-texture"
    ),
    "garden_tools": (
        "powder-coated metal keeps a fine orange-peel texture; bare steel shows wear-free bright "
        "edges; wood handles keep grain and pore scale"
    ),
    "apparel_accessories": (
        "fabric shows weave and fibre direction with natural drape and fold shadows; leather shows "
        "fine grain and pores with edge paint; metal hardware reads at real thickness with a shaped "
        "highlight"
    ),
    "sports_outdoor": (
        "technical fabric shows weave and stretch; rubber outsoles show moulded tread depth; "
        "anodised metal stays grainy rather than mirror-flat"
    ),
    "home_kitchen": (
        "wood keeps grain and pore scale with a satin finish; steel keeps tube thickness with a "
        "sharp highlight; glass shows refraction, an edge highlight and a caustic pool"
    ),
    "beauty_tools": (
        "glass and plastic read at true transparency and true wall thickness; labels stay matte with "
        "crisp edges; pumps show a clean moulded seam"
    ),
    "passive_tech": (
        "plastic is fine-matte with a crisp parting line; screens are deep black glass with a soft "
        "reflection and no content; metal is anodised with a subtle grain"
    ),
    "office_stationery": (
        "paper shows fibre and a soft edge; plastic is matte with a clean seam; metal clips keep a "
        "shaped highlight"
    ),
    "pet_supplies": (
        "silicone and rubber read matte with soft highlights; fabric shows a durable weave; moulded "
        "plastic keeps clean seams"
    ),
    "adult_games": (
        "moulded parts show a fine grain and clean seams; printed surfaces stay matte; metal fittings "
        "keep a shaped highlight"
    ),
}

_MATERIAL_RULES_DEFAULT = (
    "every material must read as the real material at real thickness — shaped highlights on metal, "
    "refraction on glass, visible fibre on fabric, soft sheen on rubber"
)

# 三段共用的收尾物理约束：接地 AO 阴影 + 禁扁平灰。
_PHYSICS_TAIL = (
    "Ground the product with an ambient-occlusion contact shadow; flat uniform grey metal and waxy "
    "plastic are forbidden."
)


def _material_rule(category_id: str) -> str:
    key = str(category_id or "").strip().lower()
    return f"{_MATERIAL_RULES.get(key, _MATERIAL_RULES_DEFAULT)}. {_PHYSICS_TAIL}"


def _promo_rim(category_id: str) -> str:
    return _PROMO_RIM.get(
        str(category_id or "").strip().lower(), "soft neutral rim light"
    )


# 明亮品类列表已并入默认策略：auto 一律明亮影棚（用户要求不出「黑黑的环境 +
# 暗产品」的图），暗色只在用户显式选「暗色质感」时使用。
STYLE_TEMPLATES: tuple[str, ...] = ("auto", "bright", "dark", "white", "lifestyle")
_BRIGHT_STYLES = {"bright", "white", "lifestyle"}


def resolve_style_template(value: str, category_id: str) -> str:
    style = str(value or "auto").strip().lower()
    if style in {"bright", "dark", "white", "lifestyle"}:
        return style
    return "bright"


def infographic_hero_layout(seed: int, style_template: str = "auto", category_id: str = "") -> str:
    layout = ("scene", "studio", "stack")[seed % 3]
    style = resolve_style_template(style_template, category_id)
    if layout != "stack":
        if style == "lifestyle":
            return "scene"
        if style == "white":
            return "studio"
    return layout


def style_is_bright(style: str) -> bool:
    return str(style or "").strip().lower() in _BRIGHT_STYLES


def _promo_lighting(category_id: str, style_template: str = "auto") -> str:
    style = resolve_style_template(style_template, category_id)
    if style == "white":
        return (
            "Studio lighting: seamless pure white background, soft shadowless even lighting, "
            "crisp product edges and a soft contact shadow so the product separates from the "
            "white background; bright airy high-key look, clean premium e-commerce finish, "
            "never washed out."
        )
    if style == "lifestyle":
        return (
            "Cinematic natural daylight in a real home or workspace setting, softly blurred "
            f"lived-in background with gentle vignetting, {_promo_rim(category_id)}, strong "
            "subject separation, product clearly visible and evenly exposed, warm colour "
            "grading; warm, clean and realistic."
        )
    if style_is_bright(style):
        return (
            "Studio lighting: bright airy warm light-grey background (not pure white) with a "
            "soft gradient falloff toward the edges, large soft diffused key light, delicate "
            "edge light, open shadows, clear subject separation, soft contact shadow, rich "
            "texture and colour, harmonious palette, premium commercial product photography; "
            "product is the unmistakable focal point, never washed out."
        )
    return (
        "Studio lighting: dark low-key background with a soft gradient falloff, "
        f"{_promo_rim(category_id)}, bright soft key light keeps the product clearly "
        "visible, open shadows, product is the brightest object, the product itself is "
        "bright, well exposed and clearly readable, never muddy or underexposed."
    )


def _promo_fragment(category_id: str, style_template: str = "auto") -> str:
    rim = _promo_rim(category_id)
    category = str(category_id or "").strip().lower()
    style = resolve_style_template(style_template, category_id)
    if style == "white":
        return (
            "Pure white seamless studio: no props, no background objects, soft contact "
            "shadow, clean e-commerce listing look, product clearly lit."
        )
    if style == "lifestyle":
        return (
            "Real lifestyle scene: a tidy modern home or workspace surface with cinematic "
            f"natural window light and a gently blurred background, {rim}, product clearly lit "
            "and in focus, harmonious warm tones. Avoid clutter."
        )
    if style_is_bright(style):
        return (
            "Bright editorial studio: warm light-grey seamless surface with a soft vertical "
            f"gradient and a softly blurred bright background, {rim}, product clearly lit with "
            "open shadows and readable detail, refined colour harmony, tidy. Avoid clutter."
        )
    if category in {"hand_tools", "auto_accessories"}:
        return (
            "Dark industrial studio: black steel surface and blurred tool cabinet behind, "
            f"{rim} raking across brushed metal, product brightly lit with open shadows, "
            "vivid colour and readable detail, the product is clearly the brightest "
            "object and never underexposed. Avoid other tools."
        )
    return (
        "Dark studio: deep charcoal surface with a softly blurred background, "
        f"{rim}, product brightly lit with open shadows, vivid colour and readable "
        "detail, the product is clearly the brightest object and never underexposed. "
        "Avoid clutter."
    )
_SELECT_SYSTEM = (
    "You are an e-commerce photo editor choosing the best frame from several AI attempts."
)

_SELECT_USER = """The image(s) before the candidates are the REAL product reference photos.
Candidates are photographic product layers, NOT finished marketing layouts.
References provide product identity only: ignore their advertising text, graphic layout,
borders, badges and collage; never reward a candidate for copying those elements.
Do not require headlines, text bands, text columns, photo-card frames or marketing copy.
@@MARKINGS@@
Compare every candidate with them: shape, parts, colours and proportions must match.
Then pick the single best candidate. Judge by:
1. product fidelity — same product as the reference, no missing or extra parts; slight deformation,
   camera-angle or placement changes, and pose changes of flexible parts (ties, straps, laces, fabric folds)
   are acceptable. Preserve readable physical product markings as required below.
   Reject substantive design changes to shape, structural parts, colour or piece counts.
2. detail correctness — preserve clearly visible functional parts. Minor small-feature
   differences due to blur, perspective, light or reflections are acceptable;
   reject only clearly wrong or missing functional structures
3. cleanliness — no extra objects, added text, artifacts, price tags, retail paper swing tags
   or barcode stickers. Do not require missing temporary retail materials as part of the product.
   Preserve attached decorative charms, leather ornaments and functional hardware, including parts
   that dangle. Sewn labels can remain.
4. composition — product complete in frame with margin, good light
5. photo-space fit — interpret the following hint ONLY as product placement and empty-space
   guidance for later composition, never as a requirement to render finished text or graphics:
   @@HINT@@
   A clean photo without title, brand or text strips must not lose points for missing typography.
@@SET@@
@@PEOPLE@@

Return ONLY JSON: {"best": <0-based index>, "scores": [<score 0-10 per image in order>]}"""

# 美国市场人物角色提示：具体可见的人种表征用于生图约束，不推断国籍。
_PEOPLE_RULE = (
    "people rule — use only a person with clearly White or Black American-market visible "
    "appearance; never use an East Asian-looking face. A person wearing or using the product "
    "is acceptable when the intended product use permits people. Prefer the face out of view; "
    "an obscured face is allowed, but a visible recognizable face fails. A full body is allowed "
    "only with the face out of view or obscured. Judge visible skin tone and other appearance "
    "only when present; do not infer citizenship or "
    "nationality from appearance. Actual wearing or use does not require visible hands or arms."
)

# 多件套件数判据（@@SET@@ 占位行的替换文本；@@N@@ = 件数）。
_SELECT_SET_RULE = (
    "6. set completeness — the reference is a set of @@N@@ separate pieces; every "
    "candidate must show exactly @@N@@ separate pieces: no missing, no merged, no extra pieces"
)
_QC_SET_RULE = (
    "5. set completeness — the reference is a set of @@N@@ separate pieces; the main photo "
    "must show exactly @@N@@ separate pieces: all @@N@@ pieces present, no missing, no merged "
    "and no extra pieces (small detail close-up thumbnails are not additional pieces). "
    "Preserve each piece's actual part counts and physical structure."
)
_SINGLE_PRODUCT_RULE = (
    "Single-product mode (set_count=1): the main photo must show exactly ONE product, "
    "not a set. Side-by-side variants or multiple displays of the same product in reference "
    "photos are NOT the required product count; do not copy their display count. "
    "Use the selected product as the identity anchor; do not demand every reference variant. "
    "Still strictly preserve the actual part counts and physical structure of that one "
    "product, including holes, handles, blades and other attached components. "
    "Detail close-up thumbnails of the same product are not additional products."
)


def _apply_set_rule(text: str, set_count: int, rule: str) -> str:
    """多件套严格按件数；单件明确忽略参考图陈列数，保留实际零件约束。"""
    try:
        count = int(set_count or 1)
    except (TypeError, ValueError):
        count = 1
    if count > 1:
        return text.replace("@@SET@@", rule.replace("@@N@@", str(count)))
    return text.replace("@@SET@@", _SINGLE_PRODUCT_RULE)


def _apply_people_rule(text: str, people_ok: bool) -> str:
    """@@PEOPLE@@ 占位行：允许出人的版式追加人物偏好；其余整行剔除。"""
    if people_ok:
        return text.replace("@@PEOPLE@@", _PEOPLE_RULE)
    return text.replace("\n@@PEOPLE@@", "")

_DEFAULT_JUDGE_HINT = "the product is complete with usable empty space for the copy"
_TEMPLATE_JUDGE_HINTS = {
    "headline_hero": "an isolated complete full-product photograph on a clean seamless studio backdrop with generous all-side space and no text, room or environment; the product is cut out and recomposed locally, so no generic S1-S4 empty-space reservation is required",
    "infographic_hero": "no lettering, photo frame or inset cards in the photo layer",
    "infographic_details": "a believable real use or wearing scene with the complete product as focal point; prefer the face out of view, an obscured face is allowed, but a visible recognizable face fails",
    "feature_cards": "a clean complete main product photo; keep detail locators away from key product structure",
    "material_macro": "a premium macro close-up photograph showcasing the product's real material and craftsmanship (texture, edge, seam, joint, fastener or finish) with an editorial studio look; the whole product need not be visible and close-up framing is intended; the material, colour, texture and finish must match the real references; never accept invented patterns, a different material or added text",
}


def template_judge_hint(template: str, skeleton: str = "", *, seed: int = 0, style_template: str = "auto", category_id: str = "") -> str:
    """Combine photo intent with safe areas only when the template uses them."""
    key = str(template or "")
    if key == "feature_cards":
        return (
            "a clean complete main product photo for locally added detail cards and numbered locators; "
            "no annotations are required in the photo layer; no generic S1-S4 empty-space reservation is required"
        )
    intent = _TEMPLATE_JUDGE_HINTS.get(key, "")
    from .layout_variants import judge_hint  # noqa: PLC0415

    space = (
        ""
        if key in {"headline_hero", "infographic_hero", "infographic_details", "white_main", "material_macro"}
        else judge_hint(skeleton)
    )
    if key == "infographic_hero":
        layout = infographic_hero_layout(seed, style_template=style_template, category_id=category_id)
        if layout == "scene":
            intent = (
                "the complete product entirely in the right half, centred near 74% image width; "
                "the left 43% is quiet low-detail continuation of the same wall and tabletop for local copy"
            )
        elif layout == "studio":
            intent = "the complete product centred on a clean pale seamless studio background"
        else:
            intent = "the complete product centred on a clean pale studio background, with no copy-area reservation"
    return "; ".join(part for part in (intent, space) if part) or _DEFAULT_JUDGE_HINT

_QC_TOLERANCE = (
    "\nACCEPTANCE THRESHOLD: Judge at normal listing viewing size, not by pixel-level inspection. "
    "Pass a recognizable, usable image of the correct product. Background style, lighting mood, "
    "unused space, exact placement, margins, mild softness, minor surface or texture differences, "
    "and small perspective differences are preferences, not rejection reasons. "
    "Minor edge contact or slight cropping of a nonessential edge is acceptable when the product "
    "and its key functional parts remain clear. Small labels may be less readable if the headline "
    "and main product remain understandable. Do not fail solely for departures from the suggested "
    "layout or photo-space hint. Require a clear visible defect before rejecting; do not infer "
    "missing or changed small features from blur, reflections or shadows. Still reject a wrong "
    "product, missing or extra set pieces, obvious deformation, clipping or erasure of key functional "
    "parts, or copy that makes the main product unrecognizable. Small hardware, screws, pivots, "
    "rivets, stitch or groove counts, slot widths and tiny surface marks are minor details; do not "
    "fail for small differences unless a key functional part is obviously missing, deformed or "
    "redesigned. Natural use poses (for example scissor blades open or closed, levers moved) and "
    "partial hand occlusion are not failures. Keep explicit people and product marking rules in "
    "force. Return only material issues, not suggestions for improvement.\n"
)


_QC_SYSTEM = (
    "You are an e-commerce listing image QA reviewer. "
    "You compare the generated image with the real product reference and reject "
    "substantive product changes or unusable layouts; minor tolerated differences "
    "listed below are not failures."
)
_QC_USER = """The first image is the primary REAL product reference. Any following images before the last are additional real references of the same product. The last image is the image under review.
Check all references before assessing the image under review:
1. product fidelity — same shape, parts, colours and proportions; no missing or extra parts.
   Tolerance for minor differences: small pose/orientation changes of flexible parts (ties, straps,
   laces, cords, fabric folds), slight deformation, camera angle, placement and perspective are NOT
   failures. Fail for missing, extra or merged parts, substantive shape/structure changes,
   changed part counts, or genuinely wrong product colours.
   Lighting, white-balance shifts and minor perspective differences are allowed; do not
   mistake them for a different product colour or structural error.
   @@MARKINGS@@
   Added text that does not exist on the reference (headline, badge, watermark, UI) is a failure.
   Temporary retail tags, price labels, barcode stickers and packaging must be absent. Check their
   absence as cleanliness, never as a missing product part. Preserve actual attached decorative
   charms, leather ornaments and functional hardware. A part hanging from a strap or loop is
   not by itself evidence of a retail tag. Judge the sellable product only. A reference person's
   gloves, clothes, jewelry, pose and other scene props do not need to match. Anatomy rules apply
   only to real people, not mannequin/head forms used to display wigs. Jewelry worn by a
   person (including earrings) is not a product part unless the listing explicitly sells it or the
   reference clearly shows it attached to the product. For wigs, compare the wig itself: a head,
   mannequin or wearer used only to display the wig is not an extra product, and differences in
   the display head or unrelated worn accessories are not product mismatches. Still reject changed
   wig length, color, bangs, hairline or style. Inspect reviewed-person anatomy only if a real person
   is visible and applicable; do not treat a display mannequin as a person-rule violation. Look closely at thin shoulder straps,
   cords, metal blades and accessory outlines. Reject mask holes, abnormal transparency or faded
   sections that erase those parts. Normal lighting and reflections on intact parts are allowed.
2. text safety — no text or graphic covers the product; labels do not overflow the canvas
3. legibility — headline and labels are readable at listing size
4. layout — the image matches the @@SKELETON@@ layout and keeps the product complete.
   A different camera angle, arrangement or background versus the reference is allowed; do not fail for that.
@@SET@@
@@PEOPLE@@

Return ONLY JSON: {"pass": true or false, "issues": ["short issue", ...]}"""


# QC 提示词里的布局描述：给代号（S1）模型看不懂，等于没做布局检查。
_QC_SKELETON_HINTS = {
    "S1": "the photo occupies the top area with a clean text band across the bottom",
    "S2": "the photo card sits on the left with a text column on the right",
    "S3": "a full-bleed photo with the product large, dominant and fully visible in the center, leaving only a narrow clear area at the top; the photo layer itself contains no headline, lettering, inset photo or collage because typography is added separately during local composition",
    "S4": "a large photo card centred with generous margins, text above and below",
}


_PHOTO_SKELETON_HINTS = {
    "S1": "a complete product in the upper area with clean empty background across the bottom",
    "S2": "a complete product on the left with clean empty background on the right",
    "S3": _QC_SKELETON_HINTS["S3"],
    "S4": "a complete product centred with generous even empty margins",
}
_PHOTO_QC_SYSTEM = (
    "You review a photographic product layer before local marketing composition. "
    "Check product fidelity, completeness, empty space and no added text, "
    "not finished advertising layout or typography."
)


def _qc_messages(
    reference_urls: list[str],
    reviewed_url: str,
    skeleton: str,
    set_count: int = 1,
    people_ok: bool = False,
    *,
    photo_layer: bool = False,
    usage_action: str = "",
    template: str = "",
    seed: int = 0,
    style_template: str = "auto",
    category_id: str = "",
) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for url in list(reference_urls or [])[:3]:
        content.append({"type": "image_url", "image_url": {"url": url}})
    content.append({"type": "image_url", "image_url": {"url": reviewed_url}})
    sk = str(skeleton or "S1").strip().upper()
    rule = _QC_USER + _QC_TOLERANCE
    if usage_action:
        rule = rule.replace(
            "\n\nReturn ONLY JSON", f"\n{usage_action_qc_rule(usage_action)}\nReturn ONLY JSON",
        )
    independent_photo = photo_layer and template in {
        "headline_hero", "infographic_hero", "infographic_details", "feature_cards", "material_macro",
    }
    hints = _QC_SKELETON_HINTS
    if photo_layer:
        hints = _PHOTO_SKELETON_HINTS
        rule = (
            "This is a photographic product layer, NOT a finished marketing layout. "
            "Reference advertising text, layout, borders, badges and collage are not targets "
            "to reproduce. Do not require a headline, brand, text band, text column or "
            "photo-card frame; typography is added separately during local composition. "
            "Check only the product and photographic composition.\n\n" + rule
        ).replace(
            "2. text safety — no text or graphic covers the product; labels do not overflow the canvas\n"
            "3. legibility — headline and labels are readable at listing size\n"
            "4. layout — the image matches the @@SKELETON@@ layout and keeps the product complete.",
            "2. photographic cleanliness — no added text, labels, graphics, inset photo or collage.\n"
            "3. framing — the product is fully visible, never cropped, with usable empty margins.\n"
            "4. composition — @@SKELETON@@; reserved areas are plain background, not rendered typography.",
        )
        if independent_photo:
            rule = rule.replace(
                "3. framing — the product is fully visible, never cropped, with usable empty margins.",
                "3. framing — the complete product is fully visible, never cropped; no generic "
                "S1-S4 empty margins or text-panel space are required; use the template-specific "
                "background and spacing requirements below as photographic guidance, not rejection "
                "criteria for blank space, margins or camera angle alone.",
            ).replace(
                "4. composition — @@SKELETON@@; reserved areas are plain background, not rendered typography.",
                "4. composition — @@SKELETON@@. Assess this template's photographic intent, "
                "not generic S1-S4 placement or reserved copy areas.",
            )
            if template == "material_macro":
                rule = rule.replace(
                    "3. framing — the complete product is fully visible, never cropped; no generic "
                    "S1-S4 empty margins or text-panel space are required; use the template-specific "
                    "background and spacing requirements below as photographic guidance, not rejection "
                    "criteria for blank space, margins or camera angle alone.",
                    "3. framing — an intentional macro close-up of the product's real material or "
                    "workmanship; the whole product does not need to be visible and close-up framing "
                    "is expected. Reject only if the depicted material, colour, texture or part clearly "
                    "contradicts the real reference product. No people, hands or body parts may appear.",
                )
    composition_hint = (
        template_judge_hint(
            template, "", seed=seed, style_template=style_template, category_id=category_id,
        )
        if independent_photo else hints.get(sk, _DEFAULT_JUDGE_HINT)
    )
    if photo_layer and template == "infographic_hero":
        composition_hint += ". The complete product photo must follow this placement, not treat it as optional: " + template_judge_hint(
            template, "", seed=seed, style_template=style_template, category_id=category_id,
        )
    content.append(
        {
            "type": "text",
            "text": _apply_people_rule(
                _apply_set_rule(
                    rule.replace("@@SKELETON@@", composition_hint).replace("@@MARKINGS@@", _MARKINGS_RULE),
                    set_count,
                    _QC_SET_RULE,
                ),
                people_ok,
            ),
        }
    )
    system = _PHOTO_QC_SYSTEM if photo_layer else _QC_SYSTEM
    if independent_photo:
        system = system.replace("completeness, empty space and no added text", "completeness and no added text")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]


def verify_candidate_messages(
    reference_urls: list[str],
    candidate_url: str,
    skeleton: str,
    set_count: int = 1,
    people_ok: bool = False,
    *,
    usage_action: str = "",
    template: str = "",
    seed: int = 0,
    style_template: str = "auto",
    category_id: str = "",
) -> list[dict[str, Any]]:
    """构造候选 hero 的视觉终检消息。"""
    return _qc_messages(
        reference_urls, candidate_url, skeleton, set_count, people_ok,
        photo_layer=True, usage_action=usage_action, template=template,
        seed=seed, style_template=style_template, category_id=category_id,
    )


_QC_REVIEW_INTRO = (
    "The first image is the primary REAL product reference. Any following images before the last "
    "are additional real references of the same product. The last image is the image under review.\n"
    "Check all references before assessing the image under review:"
)
_QC_BATCH_REVIEW_INTRO = (
    "At the top are the REAL product references (the first is primary; any following references are "
    "additional views of the same product). The image immediately after this rule is the image under review.\n"
    "Check all references before assessing the image under review:"
)
_QC_RETURN_LINE = 'Return ONLY JSON: {"pass": true or false, "issues": ["short issue", ...]}'


def composed_qc_rule(
    template: str = "",
    skeleton: str = "S1",
    set_count: int = 1,
    people_ok: bool = False,
    *,
    usage_action: str = "",
    batch: bool = False,
) -> str:
    """构造单张/批量成图终检共用的判据文本。"""

    messages = _qc_messages([], "", skeleton, set_count, people_ok, usage_action=usage_action)
    rule = messages[1]["content"][-1]["text"]
    rule = rule.replace(
        "Added text that does not exist on the reference (headline, badge, watermark, UI) is a failure.",
        "This is a locally composed marketing layout. Headline, benefit copy, numbered "
        "part markers and detail thumbnails are intentional and allowed. Small decorative or "
        "semantic icons for benefits and detail cards (including wrench icons), ribbons, badges "
        "and a separately composed background scene are also intentional and allowed. These "
        "layout elements do not need to exist physically on the real product or reference photo; "
        "do not count a graphic icon as an extra product or physical part. Small numbered "
        "markers may sit on the relevant product parts if they do not obscure key structure. "
        "Judge whether any overlay actually obscures key product structure; placement in a "
        "detail card corner or over empty background alone is not a failure. "
        "Reject fabricated product lettering or copy obscuring key structure, "
        "not legitimate marketing typography or layout graphics. Still reject missing, extra "
        "or merged physical parts, changed part counts or substantive structural changes."
    )
    rule = rule.replace(
        "2. text safety — no text or graphic covers the product; labels do not overflow the canvas",
        "2. text safety — text and graphics must not obscure key product structure; small "
        "numbered part markers on the product are allowed. Benefit/detail icons, ribbons and "
        "badges are allowed when they do not obscure key structure. Labels do not overflow the canvas",
    )
    rule += (
        "\nCOMPLETENESS: Inspect the main product photo, not the detail thumbnails. "
        "Reject obvious clipping of the main product or key structure by the photo frame "
        "(report 'product clipped by photo frame'). Minor edge contact or clipping of "
        "decorative details alone is not a failure. Do not confuse deliberate close-up "
        "thumbnails with the main product photo."
    )
    if template == "headline_hero":
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a studio poster with a complete product on a clean studio background, "
            "with readable copy separate from key product structure. AI-integrated photography "
            "and local composition are both allowed. Prefer copy on the left and product on the right; "
            "wrapping a headline across multiple lines is allowed. "
            "Also accept caption_below (caption below the product), "
            "caption_right (caption to the right of the product), or headline_above "
            "(headline above the product). Do not require a generic S1-S4 arrangement, "
            "a photo-card frame, generous even photo margins, or text both above and below."
        )
    elif template.startswith("set_"):
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a product-set marketing layout with readable copy. Do not require "
            "a generic S1-S4 arrangement. In a family, scene, or lineup layout, every main "
            "product piece must be complete. In per-piece cards, each card must show one "
            "complete named piece, not a cropped detail. In a value comparison, repeated "
            "views of the same pieces are allowed, but each piece must retain its original "
            "structure and opaque materials. Reject erased or transparent blades, background "
            "remnants, unrelated source props, and truncated pieces."
        )
    elif template == "infographic_hero":
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a complete main product photo with readable benefit copy and "
            "2-3 reliable real-detail close-up cards (a single reliable detail card is still "
            "acceptable). Accept all three local layouts: scene "
            "(a natural scene with copy on the left and the product on the right), studio "
            "(a clean studio product on the right with copy on the left), or stack "
            "(headline above, complete product in the middle, a benefit strip below the product "
            "and detail cards at the bottom). Accept 1, 2 or 3 reliable cards; do not demand "
            "three cards or invent missing details. Fail only when no reliable detail card "
            "is shown. Visible blank or unreliable cards fail; do not require a generic S1-S4 arrangement. "
            "For defects confined to one card, prefix the issue with Detail card N, "
            "numbered from left to right starting at 1. Report any main photo defect separately. "
            "Detail cards use BASIC LOCAL FIDELITY acceptance: the target part must be visible, "
            "the product and colour must match, with no obvious missing, extra, melted or "
            "misconnected parts or added advertising text. Allow natural angle, lighting, "
            "white balance, background, depth-of-field and minor texture differences. "
            "Close-ups need not show a complete product. Do not apply main-photo completeness "
            "or poster layout requirements to a detail card. Inspect card-label pairing, "
            "readability and obvious contradictions; do not reject harmless microtexture differences."
        )
    elif template == "infographic_details":
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a complete lifestyle product photo with a readable benefit caption; "
            "do not require a generic S1-S4 arrangement."
        )
    if template == "feature_cards":
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a complete hero product, readable copy, and at least one real detail "
            "close-up card of the same product, paired with at least one accurate numbered part locator "
            "on the hero. Reject a hero-only layout, missing detail cards, absent numbered part locators, "
            "or unpaired details and locators. A layout without markers must never pass. Each shown "
            "detail card must match its accurate locator and depict the corresponding physical "
            "product part; reject cards showing unrelated props or the wearer's jewelry. Do not "
            "demand a generic S1-S4 layout. "
            "A circular number matching a numbered detail card is a layout overlay, even if "
            "it sits directly on a charm, tag, or strap. Ignore that overlay when comparing "
            "physical markings; still report it if it obscures key structure, and reject any "
            "actual mismatch between the detail crop and the reference product."
        )
    elif template == "material_macro":
        rule = rule.replace(
            "4. layout — the image matches the "
            + _QC_SKELETON_HINTS.get(str(skeleton or "S1").strip().upper(), _DEFAULT_JUDGE_HINT)
            + " layout and keeps the product complete.",
            "4. layout — a material and craftsmanship poster: a large macro close-up of the "
            "product's real material or workmanship with a readable title and 1-3 short material "
            "labels. Close-up framing and partial product visibility are intentional; do not "
            "require the whole product in frame or a generic S1-S4 photo frame.",
        )
        rule = rule.replace(
            "\nCOMPLETENESS: Inspect the main product photo, not the detail thumbnails. "
            "Reject obvious clipping of the main product or key structure by the photo frame "
            "(report 'product clipped by photo frame'). Minor edge contact or clipping of "
            "decorative details alone is not a failure. Do not confuse deliberate close-up "
            "thumbnails with the main product photo.",
            "\nCOMPLETENESS: This is a deliberate material macro close-up poster, so the main "
            "photo is a close-up and partial visibility is intentional. Do not report clipping "
            "by the photo frame as a failure. Reject only if the close-up clearly contradicts the "
            "real reference product's material, colour or construction, or shows an unrelated product.",
        )
        rule += (
            "\nMATERIAL MACRO: Judge only the visible material or part region; do not fail because "
            "the rest of the product is outside the close-up frame. Reject wrong material, wrong "
            "colour, invented patterns or unrelated objects. No people, hands or body parts are allowed."
        )
    rule = rule.replace(
        _QC_SKELETON_HINTS["S3"],
        "a full-bleed product photo with separately added marketing typography; "
        "the product remains fully visible and the copy readable",
    )
    if batch:
        rule = rule.replace(_QC_REVIEW_INTRO, _QC_BATCH_REVIEW_INTRO)
        rule = rule.replace(_QC_RETURN_LINE, "")
    return rule


def verify_composed_messages(
    reference_urls: list[str],
    composed_url: str,
    skeleton: str,
    set_count: int = 1,
    people_ok: bool = False,
    *,
    template: str = "",
    usage_action: str = "",
) -> list[dict[str, Any]]:
    """成图终检：商品保真 + 文字安全 + 可读性。"""

    messages = _qc_messages(
        reference_urls, composed_url, skeleton, set_count, people_ok, usage_action=usage_action,
    )
    messages[1]["content"][-1]["text"] = composed_qc_rule(
        template, skeleton, set_count, people_ok, usage_action=usage_action,
    )
    return messages


def build_composed_batch_messages(
    reference_urls: list[str],
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """多版式成图终检合并成一次视觉调用；每个版式独立判定。"""

    content: list[dict[str, Any]] = []
    for url in list(reference_urls or [])[:3]:
        content.append({"type": "image_url", "image_url": {"url": url}})
    content.append({
        "type": "text",
        "text": (
            "The first images above are REAL product references of the same product. "
            "Below, each image under review is preceded by a label with its index, template and layout. "
            f"There are exactly {len(items)} images under review, indexed 0 through {len(items) - 1}. "
            "Judge each image independently against the real references; never let one image affect "
            "another image's verdict."
        ),
    })
    for index, item in enumerate(items):
        template = str(item.get("template") or "")
        skeleton = str(item.get("skeleton") or "S1")
        rule = composed_qc_rule(
            template,
            skeleton,
            int(item.get("set_count") or 1),
            bool(item.get("people_ok")),
            usage_action=str(item.get("usage_action") or ""),
            batch=True,
        )
        content.append({
            "type": "text",
            "text": f"Image {index} — template: {template}, layout: {skeleton.upper()}\n{rule}",
        })
        content.append({
            "type": "image_url",
            "image_url": {"url": str(item.get("composed_url") or "")},
        })
    content.append({
        "type": "text",
        "text": (
            "Return ONLY JSON with one verdict for every image index 0 through "
            f"{len(items) - 1}:\n"
            '{"items": [{"index": 0, "pass": true or false, "issues": ["short issue", ...]}, ...]}\n'
            "Use the same acceptance threshold and issue wording as a single-image review. "
            "Each index must appear exactly once."
        ),
    })
    return [{"role": "system", "content": _QC_SYSTEM}, {"role": "user", "content": content}]


def parse_composed_batch_response(
    text: str, count: int
) -> dict[int, tuple[bool, list[str]]]:
    """解析批量终检结果；缺失或不合法的下标不返回，由调用方回退单张终检。"""

    if count <= 0:
        return {}
    for value in _iter_json_values(text):
        if not isinstance(value, dict):
            continue
        items = value.get("items")
        if not isinstance(items, list):
            continue
        verdicts: dict[int, tuple[bool, list[str]]] = {}
        duplicates: set[int] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if type(index) is not int or index < 0 or index >= count:
                continue
            if type(item.get("pass")) is not bool:
                continue
            issues = item.get("issues") or []
            if isinstance(issues, str):
                issues = [issues]
            elif not isinstance(issues, list):
                continue
            parsed = [str(entry).strip()[:160] for entry in issues if str(entry or "").strip()][:4]
            if index in verdicts:
                duplicates.add(index)
                continue
            verdicts[index] = (item["pass"], parsed)
        for index in duplicates:
            verdicts.pop(index, None)
        if verdicts:
            return verdicts
    return {}


def _iter_json_values(text: str) -> list[Any]:
    """从模型回复里稳健提取 JSON 值：容忍代码围栏、前后说明和多个对象。"""
    import json

    raw = str(text or "").strip()
    if not raw:
        return []
    decoder = json.JSONDecoder()
    values: list[Any] = []
    for match in re.finditer(r"[\[{]", raw):
        try:
            value, _end = decoder.raw_decode(raw, match.start())
        except (json.JSONDecodeError, ValueError):
            continue
        if value not in values:
            values.append(value)
    return values


def _first_json_dict(text: str, required_keys: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """稳健取第一个 JSON 对象（容忍代码围栏、说明文字、多个 JSON）。"""
    for value in _iter_json_values(text):
        if isinstance(value, dict) and (not required_keys or any(key in value for key in required_keys)):
            return value
    return None


def parse_qc_response(text: str, *, strict: bool = False) -> tuple[bool, list[str]]:
    """Parse QC; composed-image strict mode never treats an invalid verdict as a pass."""

    invalid = (False, ["invalid quality check response"]) if strict else (True, [])
    dicts = [value for value in _iter_json_values(text) if isinstance(value, dict)]
    data = next((value for value in dicts if "pass" in value), dicts[0] if dicts else None)
    if data is None:
        return invalid
    if strict and type(data.get("pass")) is not bool:
        return invalid
    passed = bool(data.get("pass", True))
    reported = data.get("issues") or []
    if isinstance(reported, str):
        reported = [reported]
    elif not isinstance(reported, list):
        return invalid
    issues = [str(item).strip()[:160] for item in reported if str(item or "").strip()][:4]
    return passed, issues


# 末尾终检（只保留 5/6/7 三条）：模型对提示词末尾权重最高，可判定条目比叙述规则有效。
_FINAL_GATE = (
    "FINAL CHECK before returning the image — if any item fails, redo it: "
    "5) the whole product is inside the frame with at least 8% empty background on every side, "
    "never cropped or touching an edge; "
    "6) materials read real — shaped highlights on metal, refraction and edge highlight on glass, "
    "visible fibre on fabric, no flat grey metal, no waxy plastic; "
    "7) lighting is physical — one key direction, a grounded contact shadow under the product, "
    "no HDR halo, no crushed blacks, no over-sharpening."
)

def build_prompt(
    template: str,
    category_id: str = "",
    seed: int = 0,
    *,
    subject: str = "",
    instructions: str = "",
    skeleton: str = "",
    set_count: int = 1,
    pose: str = "",
    style_template: str = "auto",
) -> str:
    """版式构图 + 结构预留区 + 品类场景 + 保真规则。

    ``category_id`` 为空或 general 时只拼版式；命中品类时追加该大类的
    「表面/光线/氛围」描述（同品类多变体，按 ``seed`` 轮换），不改版式的留白与构图。

    ``subject``：视觉识别确认的可售主体；写明后模型不会把旁边的道具当商品。
    ``instructions``：操作者注意点（已译成英文）；作为硬约束追加在最后。
    ``skeleton``：版式结构（S1 上下分栏 / S2 左右分栏 / S3 满版叠加 / S4 贴边大卡）。
    不同结构需要的文字区位置不同，这里把对应的「商品位置 + 空区」写进提示词，
    让生图阶段就把排版空间预留出来——否则排版层只能把字缩小。

    例外：``white_main`` 不拼品类片段与结构预留——它只要求纯白背景、完整入画。

    除使用场景版式（``use_cases`` / ``action_proof``）外，都追加「商品是空的」
    规则——参考图里的内容物（如收纳筐里的衣服）是陈列道具，不是商品。
    """
    from .layout_variants import skeleton_space  # noqa: PLC0415

    key = str(template or "")
    style = resolve_style_template(style_template, category_id)
    space_rule = (
        "" if key in {
            "headline_hero", "infographic_hero", "infographic_details", "white_main", "material_macro",
        }
        else skeleton_space(skeleton)
    )
    composition = _COMPOSITIONS.get(key, _COMPOSITIONS["headline_hero"])
    variant = _INFOGRAPHIC_COMPOSITIONS_STYLES.get(style, {}).get(key)
    if variant:
        composition = variant
    if key == "infographic_hero":
        layout = infographic_hero_layout(seed, style_template=style_template, category_id=category_id)
        composition = _INFOGRAPHIC_HERO_COMPOSITIONS[layout]
        if style == "white":
            composition = composition.replace("pale neutral seamless studio background", "pure white seamless studio background")
    if space_rule:
        # S1-S4 control placement; retain template intent without stacking conflicting placement.
        if key not in {"infographic_hero", "infographic_details", "white_main"}:
            composition = composition.replace(f"{_SMALL_PRODUCT}. ", "")
        composition = (
            f"{composition} Photo safe area: {space_rule}. "
            f"{_promo_lighting(category_id, style_template=style)}"
        )
    elif key == "headline_hero":
        composition = f"{composition} {_promo_lighting(category_id, style_template='bright' if style == 'lifestyle' else style)}"
    emptiness = "" if key in _SCENE_TEMPLATES else _EMPTY_PRODUCT
    if key == "white_main":
        fragment = ""
    elif key == "headline_hero":
        # 「大字卖点」= 平面海报照片语言：纯色无缝影棚底、零环境。与「使用场景图」
        # 的生活实拍撞版（用户反馈两张太像），这里彻底分开。
        fragment = (
            f"Flat poster studio, {_promo_rim(category_id)}. Clean photographic product layer: "
            "absolutely no headline, lettering, labels, badge, inset photo, collage, border, "
            "frame or graphic layout."
        )
    elif key == "infographic_hero":
        fragment = "Clean photographic product layer only; typography and detail cards are added locally."
    elif key == "material_macro":
        fragment = (
            "Premium editorial material study: the background is an out-of-focus extension "
            "of the product surface or a clean neutral studio surface; no props, no people, "
            "no hands. " + _promo_lighting(category_id, style_template=style)
        )
    else:
        fragment = _promo_fragment(
            category_id, style_template="lifestyle" if key in _SCENE_TEMPLATES else style,
        )
    if key == "white_main":
        frame_fit = ""
    elif key in _SCENE_TEMPLATES:
        frame_fit = _SCENE_FRAME_FIT
    elif key == "infographic_hero":
        frame_fit = "Keep the whole product fully visible and never cropped; local composition controls its final placement."
    elif key == "material_macro":
        frame_fit = (
            "Deliberate extreme macro close-up: the material or workmanship detail fills "
            "the frame and the whole product does not need to be visible; never show a "
            "different product or invent a different material."
        )
    else:
        frame_fit = _FRAME_FIT
    # 全局口径「可出人、不露脸」：白底主图（平台主图/抠图用途）、套装（用户确认
    # 套装不能有人）与材质微距（只拍材质本体）保持纯商品。
    media_rules = (
        _MEDIA_RULES_PRODUCT_ONLY
        if key in {"white_main", "material_macro"} or int(set_count or 1) > 1
        else MEDIA_RULES
    )
    subject_rule = (
        f"The product is exactly: {str(subject).strip()[:200]}."
        if str(subject or "").strip()
        else ""
    )
    instruction_text = str(instructions or "").strip()
    instruction_rule = (
        # 截断窗口要容得下「场景句 + 不画字/不改设计硬约束」——截太短会把
        # 末尾的硬约束静默切掉（「never render any text」进不了提示词）。
        f"Follow strictly: {instruction_text[:460].rstrip('.')}."
        if instruction_text
        else ""
    )
    set_rule = _SINGLE_PRODUCT_RULE
    count = max(1, int(set_count or 1))
    if count > 1:
        set_rule = (
            f"This is a set of {count} separate pieces. Show all {count} pieces together "
            "exactly as arranged in the reference images; every piece fully visible, "
            "do not merge pieces, do not omit any."
        )
    pose_text = ""
    if key != "white_main" and str(pose or "").strip():
        from .marketing_poses import pose_rule  # noqa: PLC0415

        pose_text = pose_rule(str(pose), set_count=count)
    from .premium_prompts import build_category_pack  # noqa: PLC0415

    category_pack = build_category_pack(category_id)
    # 2026-12-05 回滚：材质长句与 FINAL GATE 只重复已有约束，把提示词从 ~2400
    # 顶到 3170，反而让模型丢主约束（任务 146 把黑帽画成粉色）。这里只保留
    # 品类包这一条正向信息（这个商品有哪些部件/什么材质）。
    return " ".join(
        part
        for part in (
            composition,
            subject_rule,
            set_rule,
            pose_text,
            emptiness,
            frame_fit,
            fragment,
            instruction_rule,
            media_rules,
            category_pack,
        )
        if part
    )


def _data_url(content: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(content).decode()


def _judge_data_url(content: bytes, max_edge: int = 1024) -> str:
    """打分用的缩略图：长边压到 1024 再编码。

    打分只看构图/畸形/杂物，不需要 2048 原图的细节；原图 base64 会让请求体
    大好几倍，拖慢择优并挤占视觉模型的上下文。
    """
    try:
        from io import BytesIO

        from PIL import Image  # noqa: PLC0415

        with Image.open(BytesIO(content)) as opened:
            frame = opened.convert("RGB")
            longest = max(frame.size)
            if longest > max_edge:
                scale = max_edge / float(longest)
                frame = frame.resize(
                    (max(1, int(frame.width * scale)), max(1, int(frame.height * scale))),
                    Image.LANCZOS,
                )
            buffer = BytesIO()
            frame.save(buffer, format="JPEG", quality=82)
            content = buffer.getvalue()
    except Exception:  # noqa: BLE001 - 缩略图失败就退回原图
        pass
    return _data_url(content)


def judge_order(
    candidates: list[bytes],
    *,
    complete: Callable[[list[dict[str, Any]]], str],
    structure_hint: str = "",
    reference_data_urls: list[str] | None = None,
    set_count: int = 1,
    people_ok: bool = False,
    usage_action: str = "",
) -> list[int]:
    """按视觉打分返回候选顺序（最佳在前）。

    ``reference_data_urls``：真实商品参考图（已压到视觉尺寸）。打分时同时看
    参考图和候选，商品变形/缺件的候选会被压分——这是拦住「好看但不是这个
    商品」的关键。任何异常都按原顺序返回，不阻断出图。
    """
    fallback = list(range(len(candidates)))
    if len(candidates) <= 1:
        return fallback
    try:
        hint = str(structure_hint or "").strip() or _DEFAULT_JUDGE_HINT
        if usage_action:
            hint += (
                f". Optional preferred use evidence: {usage_action} "
                "A visible action is only a soft tie-breaker; rank a clean static product photo equally "
                "when it shows the exact complete product more faithfully. Never reward an action that "
                "adds props or obscures product structure."
            )
        content: list[dict[str, Any]] = []
        for url in list(reference_data_urls or [])[:3]:
            content.append({"type": "image_url", "image_url": {"url": url}})
        for candidate in candidates[:4]:
            content.append(
                {"type": "image_url", "image_url": {"url": _judge_data_url(candidate)}}
            )
        content.append(
            {
                "type": "text",
                "text": _apply_people_rule(
                    _apply_set_rule(
                        _SELECT_USER.replace("@@HINT@@", hint).replace("@@MARKINGS@@", _MARKINGS_RULE) + _QC_TOLERANCE,
                        set_count, _SELECT_SET_RULE
                    ),
                    people_ok,
                ),
            }
        )
        messages = [
            {"role": "system", "content": _SELECT_SYSTEM},
            {"role": "user", "content": content},
        ]
        raw = str(complete(messages) or "")
        data = _first_json_dict(raw, ("scores", "best"))
        if data is None:
            return fallback
        scores = data.get("scores")
        if not isinstance(scores, list) or len(scores) < len(candidates):
            best = int(data.get("best", 0))
            if 0 <= best < len(candidates):
                return [best] + [i for i in fallback if i != best]
            return fallback
        def _score(index: int) -> float:
            try:
                return float(scores[index] or 0)
            except (TypeError, ValueError):
                return 0.0

        order = sorted(fallback, key=_score, reverse=True)
        return order
    except Exception:  # noqa: BLE001
        return fallback


def pick_best(
    candidates: list[bytes],
    *,
    complete: Callable[[list[dict[str, Any]]], str],
    structure_hint: str = "",
    reference_data_urls: list[str] | None = None,
    set_count: int = 1,
    people_ok: bool = False,
    usage_action: str = "",
) -> int:
    """视觉打分选最佳；任何异常返回 0（第一张）。"""

    order = judge_order(
        candidates,
        complete=complete,
        structure_hint=structure_hint,
        reference_data_urls=reference_data_urls,
        set_count=set_count,
        people_ok=people_ok,
        usage_action=usage_action,
    )
    return order[0] if order else 0


def generate_best(
    *,
    prompt: str,
    refs: list[str],
    render: Callable[[str, list[str]], bytes],
    complete: Callable[[list[dict[str, Any]]], str],
    count: int = CANDIDATE_COUNT,
    structure_hint: str = "",
    reference_data_urls: list[str] | None = None,
    verify: Callable[[bytes], bool] | None = None,
    gate: Callable[[bytes], bool] | None = None,
    set_count: int = 1,
    people_ok: bool = False,
    usage_action: str = "",
    require_verified: bool = False,
) -> bytes:
    """生成 count 张候选 → 本地构图门 → 参考图排序 → 逐个终检。

    ``gate`` 是本地硬门槛（如商品贴边/占满画面），不合格候选不会进入择优。
    """
    candidates: list[bytes] = []
    # 多候选并行生成：生图是网络等待，串行会白白多等一轮；图片侧有全局信号量
    # 限流，这里只把小批量候选并发起来，不放大上游压力。
    if count > 1:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        from contextvars import copy_context  # noqa: PLC0415

        def _render_one(_index: int) -> bytes:
            try:
                return render(prompt, refs)
            except Exception:  # noqa: BLE001
                return b""

        with ThreadPoolExecutor(max_workers=min(2, count)) as pool:
            futures = [pool.submit(copy_context().run, _render_one, index) for index in range(count)]
            results = [future.result() for future in futures]
    else:
        try:
            results = [render(prompt, refs)]
        except Exception:  # noqa: BLE001
            results = []
    for content in results:
        if content:
            candidates.append(content)
    if not candidates:
        return b""
    if callable(gate):
        candidates = [content for content in candidates if gate(content)]
        if not candidates:
            return b""
    order = judge_order(
        candidates,
        complete=complete,
        structure_hint=structure_hint,
        reference_data_urls=reference_data_urls,
        set_count=set_count,
        people_ok=people_ok,
        usage_action=usage_action,
    )
    if callable(verify):
        for index in order:
            try:
                if verify(candidates[index]):
                    return candidates[index]
            except Exception:  # noqa: BLE001 - 继续验证其他候选
                continue
        if require_verified:
            return b""
    return candidates[order[0]] if order else candidates[0]


# ── 编号标注：视觉标坐标（0-1000 归一化）─────────────────────────
_CALLOUT_SYSTEM = (
    "You identify real, clearly visible parts of any product in a photo for accurate "
    "callout annotations and close-up crops. Never invent features. Coordinates are "
    "normalized 0-1000 with origin at the top-left of the image."
)

_CALLOUT_USER = """Look at this final product photo and return up to {limit} visually distinct, useful
parts that are clearly visible on the product itself and suitable both for a numbered
callout and a close-up crop. Use product-specific parts (for example embroidery, seam,
vent hole, zipper, handle, jaw, or connector), never assume a category.

For each part, give a short factual English label and the point at the exact visible
part centre. Also provide a tight normalized crop box [x1,y1,x2,y2] from 0 to 1000
that contains the complete feature plus a small amount of surrounding product context.
Do not select background, generic surface, or details too small/blurred to identify.
Do not return guessed features or marketing benefits.

Return ONLY JSON: {{"parts": [{{"label": "<short factual label>", "x": <0-1000>,
"y": <0-1000>, "bbox": [<x1>,<y1>,<x2>,<y2>]}}]}}"""


def build_callout_messages(hero_data_url: str, *, limit: int = 4) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": _CALLOUT_SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": hero_data_url}},
                {"type": "text", "text": _CALLOUT_USER.format(limit=max(1, min(4, int(limit))))},
            ],
        },
    ]


# ── 细节块部位识别（通用，不限定品类）─────────────────────────────
# 编号标注那套提示词写死了工具件（jaws/ratchet…），拿它给帽子会标出根本不存在的
# 部位。细节微距要的是「这张图里真实可见的几个部位」，所以单独一套通用提示词：
# 只要求模型说清楚商品自己的部位名（帽檐/织带/拉链…），坐标落在部位中心。
_DETAIL_PARTS_SYSTEM = (
    "You identify real, clearly visible parts of a product in a photo so they can be "
    "photographed as close-ups. Never invent features that are not visible."
)
_DETAIL_PARTS_USER = """Look at this product photo and pick up to {limit} real, visually distinct
parts of THIS product that a close-up shot could show.

Use short English labels (1-3 words) that name actual visible parts of this exact product,
for example brim / crown / seam for a hat, zipper / lining / strap for a bag,
handle / jaw / pivot for a tool. Never reuse a label.

Coordinates are normalized 0-1000 with origin at the top-left of the image and must sit
on the CENTRE of that part in the photo.

Return ONLY JSON: {{"parts": [{{"label": "<1-3 word English label>", "x": <0-1000>, "y": <0-1000>}}]}}
"""


def build_detail_parts_messages(
    hero_data_url: str, *, limit: int = 4
) -> list[dict[str, Any]]:
    """通用部位识别：为细节微距块找真实部位（分品类都能用）。"""
    return [
        {"role": "system", "content": _DETAIL_PARTS_SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": hero_data_url}},
                {
                    "type": "text",
                    "text": _DETAIL_PARTS_USER.format(limit=max(1, min(8, int(limit)))),
                },
            ],
        },
    ]


def _callout_number(value: Any, *, percent_scale: bool = True) -> float | None:
    """解析坐标数字：兼容数字字符串与 '45%' 写法。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value or "").strip()
        if not text:
            return None
        percent = text.endswith("%")
        if percent:
            text = text[:-1].strip()
        try:
            number = float(text)
        except ValueError:
            return None
        if percent and percent_scale:
            number *= 10.0
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _callout_xy(item: dict) -> tuple[float, float] | None:
    """读取点位坐标：兼容 x/y、center/position/point/coordinates 等别名。"""
    for key in ("x", "center_x", "cx"):
        for y_key in ("y", "center_y", "cy"):
            if key in item and y_key in item:
                x = _callout_number(item.get(key))
                y = _callout_number(item.get(y_key))
                if x is not None and y is not None:
                    return x, y
    for key in ("center", "position", "point", "coordinates", "coord"):
        value = item.get(key)
        if isinstance(value, dict):
            pair = _callout_xy(value)
            if pair:
                return pair
        elif isinstance(value, (list, tuple)) and len(value) >= 2:
            x = _callout_number(value[0])
            y = _callout_number(value[1])
            if x is not None and y is not None:
                return x, y
    return None


def _repair_callout_json(text: str) -> str:
    """修复视觉 JSON 常见小毛病：漏写 "y": 键、尾随逗号。"""
    raw = str(text or "")
    raw = re.sub(
        r'("x"\s*:\s*-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)(\s*[,}\]])',
        r'\1, "y": \2\3',
        raw,
    )
    raw = re.sub(r",\s*([}\]])", r"\1", raw)
    return raw


def _find_callout_parts(text: str) -> list | None:
    for data in _iter_json_values(text):
        if isinstance(data, dict):
            for key in ("parts", "details", "items", "components", "features"):
                candidate = data.get(key)
                if isinstance(candidate, list):
                    return candidate
        elif isinstance(data, list) and any(isinstance(entry, dict) for entry in data):
            return data
    return None


def _normalize_callout_item(item: dict) -> dict | None:
    bbox_value = item.get("bbox") or item.get("bounding_box") or item.get("box")
    bbox: list[float] = []
    if isinstance(bbox_value, (list, tuple)) and len(bbox_value) == 4:
        try:
            numbers = [_callout_number(value) for value in bbox_value]
            if all(number is not None for number in numbers):
                if max(numbers) <= 1.0 and any(0 < number < 1 for number in numbers):
                    numbers = [number * 1000.0 for number in numbers]
                bbox = [max(0.0, min(1000.0, float(number))) for number in numbers]
        except (TypeError, ValueError):
            bbox = []
        if bbox and not (bbox[2] > bbox[0] and bbox[3] > bbox[1]):
            bbox = []
    pair = _callout_xy(item)
    if pair is None and bbox:
        pair = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
    if pair is None:
        return None
    x, y = pair
    # 视觉偶尔返回 0-1 归一化坐标：统一换算到 0-1000。
    if 0 <= x <= 1 and 0 <= y <= 1 and (0 < x < 1 or 0 < y < 1):
        x, y = x * 1000.0, y * 1000.0
    if not (0 <= x <= 1000 and 0 <= y <= 1000):
        return None
    label = str(
        item.get("label") or item.get("part") or item.get("name")
        or item.get("feature") or item.get("title") or ""
    ).strip()[:28] or "Detail"
    return {"label": label, "x": x, "y": y, "bbox": bbox}


def _extract_callout_fields(fragment: str) -> dict:
    """JSON 整体损坏时，从单个部位对象碎片里按字段抢救。"""
    data: dict[str, Any] = {}
    label_match = re.search(
        r'"(?:label|part|name|feature|title)"\s*:\s*"([^"]*)"', fragment
    )
    if label_match:
        data["label"] = label_match.group(1)
    xy_match = re.search(
        r'"x"\s*:\s*(-?\d+(?:\.\d+)?)\s*,\s*"y"\s*:\s*(-?\d+(?:\.\d+)?)',
        fragment,
    )
    if xy_match:
        data["x"] = float(xy_match.group(1))
        data["y"] = float(xy_match.group(2))
    bbox_match = re.search(
        r'"(?:bbox|bounding_box|box)"\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*'
        r'(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]',
        fragment,
    )
    if bbox_match:
        data["bbox"] = [float(bbox_match.group(index)) for index in range(1, 5)]
    return data


def parse_callout_response(text: str) -> list[dict]:
    raw = str(text or "")
    repaired = _repair_callout_json(raw)
    parts_raw = _find_callout_parts(raw)
    if parts_raw is None and repaired != raw:
        parts_raw = _find_callout_parts(repaired)
    parts: list[dict] = []
    if parts_raw is not None:
        for item in parts_raw[:8]:
            if not isinstance(item, dict):
                continue
            entry = _normalize_callout_item(item)
            if entry:
                parts.append(entry)
    if parts:
        return parts
    # 整体 JSON 损坏（缺键/缺逗号/截断）时按单个部位对象碎片抢救。
    for fragment in re.findall(r"\{[^{}]*\}", repaired):
        if not any(key in fragment for key in ('"x"', '"y"', '"bbox"', '"label"')):
            continue
        try:
            data = json.loads(fragment)
        except Exception:  # noqa: BLE001
            data = _extract_callout_fields(fragment)
        if isinstance(data, dict):
            entry = _normalize_callout_item(data)
            if entry:
                parts.append(entry)
        if len(parts) >= 8:
            break
    return parts


# ── 第二段定位：在局部放大图里精确化第一段的网格锚点 ─────────────────────
_CALLOUT_REFINE_SYSTEM = (
    "You refine the location of one product part inside a close-up crop."
)

_CALLOUT_REFINE_USER = """This is a close-up crop of a product. Locate the part described as "{label}".
Return ONLY JSON: {{"x": <0-1000>, "y": <0-1000>}} pointing at its centre in THIS crop.
If the part is not visible in this crop, return {{"x": -1, "y": -1}}."""


def build_callout_refine_messages(crop_data_url: str, label: str) -> list[dict[str, Any]]:
    """局部精修请求：只问一个部件，在裁剪图里给 0-1000 坐标。"""
    return [
        {"role": "system", "content": _CALLOUT_REFINE_SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": crop_data_url}},
                {
                    "type": "text",
                    "text": _CALLOUT_REFINE_USER.format(
                        label=str(label or "the part")[:60]
                    ),
                },
            ],
        },
    ]


def parse_callout_refine_response(text: str) -> tuple[float, float] | None:
    """解析局部精修坐标；模型说看不见（-1）或返回非法值时返回 None。"""
    raw = str(text or "")
    repaired = _repair_callout_json(raw)
    values = [*_iter_json_values(raw), *_iter_json_values(repaired)]
    for data in values:
        if not isinstance(data, dict):
            continue
        pair = _callout_xy(data)
        if pair is None:
            continue
        x, y = pair
        if 0 <= x <= 1 and 0 <= y <= 1 and (0 < x < 1 or 0 < y < 1):
            x, y = x * 1000.0, y * 1000.0
        if not (0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0):
            continue
        return x, y
    return None


_CALLOUT_REFINE_BATCH_SYSTEM = (
    "You refine the locations of several product parts inside their own close-up crops."
)

_CALLOUT_REFINE_BATCH_USER = """The message contains {count} close-up crop images, each preceded by its image number and part label.
For EACH image, locate its named part and return the centre point inside THAT image's own crop,
with coordinates 0-1000 from the top-left of that crop.
Return ONLY JSON: {{"items": [{{"index": 1, "x": <0-1000>, "y": <0-1000>}}, ...]}}
Include exactly one item for every image, where index is the 1-based image number.
If a part is not visible in its image, return {{"index": n, "x": -1, "y": -1}} for that image.
Never borrow or copy coordinates from another image."""


def build_callout_refine_batch_messages(
    crops: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """一次请求精修多个部位的局部裁片，减少多次往返调用。

    每个裁片后紧跟它的编号与部位名（与细节选图消息同一约定），并在末尾
    再列一遍编号清单，降低多图场景下模型把裁片与部位对应错位的概率。
    """
    items = list(crops or [])
    content: list[dict[str, Any]] = []
    for index, (crop_data_url, label) in enumerate(items, start=1):
        content.append({"type": "image_url", "image_url": {"url": crop_data_url}})
        content.append({
            "type": "text",
            "text": f"Image {index} — part: {str(label or 'the part')[:60]}",
        })
    labels = "; ".join(
        f"{index} = {str(label or 'the part')[:60]}"
        for index, (_url, label) in enumerate(items, start=1)
    )
    content.append({
        "type": "text",
        "text": _CALLOUT_REFINE_BATCH_USER.format(count=len(items))
        + (f"\nImage order: {labels}." if labels else ""),
    })
    return [
        {"role": "system", "content": _CALLOUT_REFINE_BATCH_SYSTEM},
        {"role": "user", "content": content},
    ]


def parse_callout_refine_batch_response(
    text: str, count: int
) -> dict[int, tuple[float, float]]:
    """解析批量精修响应；返回 {0-based 序号: (x, y)}，未看见/非法项直接跳过。"""
    total = max(0, int(count))
    if total <= 0:
        return {}
    raw = str(text or "")
    repaired = _repair_callout_json(raw)
    values = [*_iter_json_values(raw), *_iter_json_values(repaired)]
    result: dict[int, tuple[float, float]] = {}
    for data in values:
        entries: list[Any] | None = None
        if isinstance(data, dict):
            for key in ("items", "parts", "results", "points"):
                if isinstance(data.get(key), list):
                    entries = data[key]
                    break
            if entries is None and any(key in data for key in ("index", "image", "i")):
                entries = [data]
        elif isinstance(data, list) and any(isinstance(entry, dict) for entry in data):
            entries = data
        if not entries:
            continue
        indexed: list[tuple[Any, int]] = []
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            raw_index = entry.get("index", entry.get("image", entry.get("i", position + 1)))
            try:
                number = int(raw_index)
            except (TypeError, ValueError):
                number = position + 1
            indexed.append((entry, number))
        # 个别模型会返回 0 起始下标；只要出现 0 就按 0 起始解释，避免整体错位。
        zero_based = any(number == 0 for _entry, number in indexed)
        for position, (entry, number) in enumerate(indexed):
            slot = number if zero_based else number - 1
            if not (0 <= slot < total):
                continue
            if slot in result:
                continue
            pair = _callout_xy(entry)
            if pair is None:
                continue
            x, y = pair
            if 0 <= x <= 1 and 0 <= y <= 1 and (0 < x < 1 or 0 < y < 1):
                x, y = x * 1000.0, y * 1000.0
            if not (0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0):
                continue
            result[slot] = (x, y)
    return result


# ── 参考图选择：从原始轮播里挑最干净的 1–2 张给生图模型 ─────────────────
#
# 1688 轮播里大量是带中文大字/拼贴/参数表的营销图；直接拿前两张当参考，
# 模型会把文字、箭头、拼贴一起学进照片层，导致商品变形。这里先让视觉模型
# 挑出「商品完整、无文字水印、无拼贴」的图，再交给 Seedream。
_REFERENCE_SELECT_SYSTEM = (
    "You choose the cleanest product reference photos for AI product re-shooting."
)

_REFERENCE_SELECT_USER = """These are candidate photos of the same product, in the given order.
Pick the 1-4 photos that are BEST as product references for AI re-shooting.
Requirements:
- the product is fully visible and unobstructed
- no text, no watermark, no logo overlay, no collage, no hands
- plain or clean background preferred
- prefer different camera angles/orientations across the selected photos, and include
  at least one clean upright full-product shot
Return ONLY JSON: {"best": [<0-based indices, best first>]}"""


def build_reference_select_messages(data_urls: list[str]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": url}}
        for url in list(data_urls or [])[:6]
        if str(url or "").startswith("data:image/")
    ]
    content.append({"type": "text", "text": _REFERENCE_SELECT_USER})
    return [
        {"role": "system", "content": _REFERENCE_SELECT_SYSTEM},
        {"role": "user", "content": content},
    ]


def parse_reference_select_response(text: str, count: int) -> list[int]:
    """解析参考图选择结果；非法项丢弃，最多返回 2 个。"""
    data = _first_json_dict(str(text or ""), ("best",))
    if data is None:
        return []
    best = data.get("best")
    if not isinstance(best, list):
        return []
    picked: list[int] = []
    for item in best:
        try:
            index = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= index < int(count) and index not in picked:
            picked.append(index)
        if len(picked) >= 4:
            break
    return picked


# ── 细节近景选择：细节卡从原始商品图挑真实局部，不再从 AI 主图裁 ──────────────
_DETAIL_PICK_SYSTEM = "You pick clean close-up product photos and name the visible part."

_DETAIL_PICK_USER = """These images are from the original listing.
Pick up to 4 CANDIDATE images that are CLEAN CLOSE-UPS of one product part
(jaws, teeth, blade, ratchet, pivot, grip, lever, cable, handle, strap, zipper,
pocket, stitching, clasp, base).

Requirements:
- the part is clearly visible and fills most of the frame
- each picked candidate must show a DIFFERENT product part; never pick two shots of the same part
- every label must be UNIQUE across picks (no repeated labels)
- prefer variety across parts (e.g. head, joint, grip, base) over several shots of one area
- no text, no watermark, no logo overlay, no collage, no hands or people, no packaging
- skip posters, spec tables, plain full-product shots and near-duplicates
- for each picked candidate give a 2-3 word English label naming a physical part
  that is ACTUALLY visible; never invent a part, never use a slogan
- if the first image is marked REFERENCE PRODUCT, every picked candidate must show
  that SAME product, colour and material; skip other colourways and variants

Return ONLY JSON: {"items": [{"index": <candidate number>, "label": "<2-3 words>"}]}"""


def build_detail_pick_messages(
    data_urls: list[str], *, reference_data_url: str = "", set_count: int = 1
) -> list[dict[str, Any]]:
    """细节选图消息：可选的参考图固定放第一张，候选图前标注 CANDIDATE 编号。

    给每个候选图单独加一行编号文本，比让模型自己数图片位置可靠；编号从 0 开始，
    与 ``parse_detail_pick_response`` 的返回值一一对应。

    ``set_count`` > 1（套装）：追加覆盖不同件的约束，避免四张细节卡全是同一件。
    """
    candidates = [
        str(url or "")
        for url in list(data_urls or [])[:12]
        if str(url or "").startswith("data:image/")
    ]
    content: list[dict[str, Any]] = []
    if str(reference_data_url or "").startswith("data:image/"):
        content.append({"type": "image_url", "image_url": {"url": reference_data_url}})
        content.append({"type": "text", "text": "REFERENCE PRODUCT (exact colour and material)"})
    for index, url in enumerate(candidates):
        content.append({"type": "image_url", "image_url": {"url": url}})
        content.append({"type": "text", "text": f"CANDIDATE {index}"})
    user_text = _DETAIL_PICK_USER
    try:
        count = int(set_count or 1)
    except (TypeError, ValueError):
        count = 1
    if count > 1:
        user_text += (
            f"\nThis product is a set of {count} separate pieces: prefer close-ups that "
            "cover DIFFERENT pieces of the set; do not spend several picks on the same piece."
        )
    content.append({"type": "text", "text": user_text})
    return [
        {"role": "system", "content": _DETAIL_PICK_SYSTEM},
        {"role": "user", "content": content},
    ]


def parse_detail_pick_response(
    text: str, count: int, *, limit: int = 4
) -> list[tuple[int, str]]:
    """解析细节近景选择：返回 [(图片序号, 部位标签)]，非法项丢弃。"""
    data = _first_json_dict(str(text or ""), ("items",))
    if data is None:
        return []
    items = data.get("items")
    if not isinstance(items, list):
        return []
    picked: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        label = str(item.get("label") or "").strip()
        if not (0 <= index < int(count)) or index in seen or not label:
            continue
        # 中文防护：标签会画进细节卡，非 ASCII 直接丢弃该候选。
        if not label.isascii():
            continue
        seen.add(index)
        picked.append((index, label[:40]))
        if len(picked) >= max(1, int(limit)):
            break
    return picked


# ── 材质微距候选识别：只从真实高清原图里找可证明的工艺/材质区域 ─────────────
_MATERIAL_PICK_SYSTEM = (
    "You identify real, clearly visible material or workmanship evidence in product photos. "
    "Never infer a material from colour, lighting, blur or a generic surface."
)
_MATERIAL_PICK_USER = """The images below are ORIGINAL PRODUCT PHOTOS from the listing.
Pick up to {limit} candidates that show a real, clearly visible material or workmanship detail
of the exact reference product. This is for a truthful close-up card, so choose evidence such as
brushed metal grain, leather grain, stitching, woven fabric, rubber texture, wood grain, a zipper
finish, seam, weld, connector or surface treatment only when it is visibly present.

For every picked candidate return:
- a short factual English label (1-3 words)
- the visible material or workmanship name (2-5 words)
- a tight bbox [x1,y1,x2,y2] in normalized 0-1000 coordinates around the evidence, with a
  little surrounding product context
- confidence from 0 to 1

Rules:
- use the REFERENCE PRODUCT image as the exact colour/product anchor
- skip other colourways, packaging, posters, spec tables, logos, watermarks, people and text
- skip regions that are only a colour patch, reflection, shadow or too small/blurred to verify
- each pick must cover a DIFFERENT physical evidence area; never invent stitches, grain, parts or
  material names
- preserve the original aspect ratio of the crop; do not require a square crop

Return ONLY JSON: {{"items": [{{"index": <candidate number>, "label": "<label>",
"material": "<visible material/evidence>", "bbox": [<x1>,<y1>,<x2>,<y2>],
"confidence": <0-1>}}]}}"""


def build_material_pick_messages(
    data_urls: list[str], *, reference_data_url: str = "", limit: int = 3,
    allow_closeup: bool = False,
) -> list[dict[str, Any]]:
    """材质选区消息：只使用真实原图；普通清晰图允许较宽的真实近景。"""
    candidates = [
        str(url or "")
        for url in list(data_urls or [])[:12]
        if str(url or "").startswith("data:image/")
    ]
    content: list[dict[str, Any]] = []
    if str(reference_data_url or "").startswith("data:image/"):
        content.append({"type": "image_url", "image_url": {"url": reference_data_url}})
        content.append({"type": "text", "text": "REFERENCE PRODUCT (exact colour and material)"})
    for index, url in enumerate(candidates):
        content.append({"type": "image_url", "image_url": {"url": url}})
        content.append({"type": "text", "text": f"CANDIDATE {index}"})
    content.append({
        "type": "text",
        "text": _MATERIAL_PICK_USER.format(limit=max(1, min(3, int(limit)))) + (
            "\nSome originals have ordinary resolution. For these, choose a wider, clearly "
            "visible product close-up with surrounding context rather than a tiny texture crop. "
            "Use labels naming only visible parts or workmanship; do not claim microscopic "
            "grain, precise material grades or hidden properties. Return no picks when unclear."
            if allow_closeup else ""
        ),
    })
    return [
        {"role": "system", "content": _MATERIAL_PICK_SYSTEM},
        {"role": "user", "content": content},
    ]


def parse_material_pick_response(
    text: str, count: int, *, limit: int = 3, min_confidence: float = 0.65,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """解析材质候选；strict 区分无效响应和已确认无候选，兼容旧调用。"""
    import math
    import re

    data = next(
        (value for value in _iter_json_values(text) if isinstance(value, dict) and "items" in value),
        None,
    )
    if data is None:
        if strict:
            raise ValueError("invalid material evidence response")
        return []
    items = data.get("items")
    if not isinstance(items, list):
        if strict:
            raise ValueError("material evidence items must be a list")
        return []
    picked: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    seen_labels: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            raw_index = item.get("index")
            index = int(raw_index)
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError, OverflowError):
            continue
        bbox_raw = item.get("bbox")
        if not isinstance(bbox_raw, (list, tuple)) or len(bbox_raw) != 4:
            continue
        try:
            raw_bbox = [float(value) for value in bbox_raw]
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence) or any(not math.isfinite(value) for value in raw_bbox):
            continue
        bbox = [max(0.0, min(1000.0, value)) for value in raw_bbox]
        if not (0 <= index < int(count)):
            continue
        if not (float(min_confidence) <= confidence <= 1.0):
            continue
        if not (bbox[2] > bbox[0] and bbox[3] > bbox[1]):
            continue
        # 过窄/过扁的框通常是模型误报的线条、反光或水印，不足以支撑一张材质卡。
        if (bbox[2] - bbox[0]) < 35.0 or (bbox[3] - bbox[1]) < 35.0:
            continue
        label = str(item.get("label") or "").strip()[:40]
        material = str(item.get("material") or "").strip()[:60]
        label_key = re.sub(r"[^a-z0-9]+", "", label.casefold())
        item_key = (index, label_key)
        if not label or not material or not label.isascii() or label_key in seen_labels or item_key in seen:
            continue
        seen.add(item_key)
        seen_labels.add(label_key)
        picked.append({
            "index": index,
            "label": label,
            "material": material,
            "bbox": bbox,
            "confidence": confidence,
        })
        if len(picked) >= max(1, min(3, int(limit))):
            break
    return picked


# ── 套件识别：多件套（如 3 把钳子一套）必须按件数生成 ───────────────────
_SET_COUNT_SYSTEM = "You count the separate tools in a product listing image."

_SET_COUNT_USER = """Count the separate product pieces shown in these product photos.
A single product = 1. A set of three pliers = 3.
Count ONLY the actual sellable pieces a buyer receives (garments, tools, items).
Never count hangers, mannequins, stands, racks, packaging, boxes, stickers, badges,
decorative graphics, close-up insets or anything printed on the photo as a piece.
Styling accessories placed for the photo (handbags, shoes, belts, jewellery, hats,
sunglasses) are NOT pieces unless the listing text names them.
Layers of one garment (lining, collar, hood, belt) are not separate pieces.
If the pieces are distinguishable, also name each piece with a short English label
(2-4 words, no brand names, no invented parts) and give the centre of each piece.
{listing_line}
Return ONLY JSON: {{"count": <integer 1-8>, "pieces": [{{"name": "<short English piece name>", "x": <0-1000>, "y": <0-1000>}}, ...]}}
x and y are the piece centre on the first photo, normalised 0-1000 from its top-left."""

_LISTING_NAMES_LINE = (
    "The listing text names these pieces: {names}. When they match what you see, use "
    "these EXACT names (one per piece); count the pieces independently of the list and "
    "never invent pieces to fill it."
)


def build_set_count_messages(
    image_data_urls: str | list[str], listing_names: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """数件数消息。支持多张参考图：套件的不同件可能分散在不同角度的图里，
    单看一张容易数少；多喂几张（最多 3 张）由视觉综合判断。

    ``image_data_urls`` 兼容单个 URL 字符串（旧调用）。"""
    urls = (
        [image_data_urls]
        if isinstance(image_data_urls, str)
        else [str(url or "") for url in (image_data_urls or []) if str(url or "").strip()]
    )
    names = [
        str(item or "").strip()[:40]
        for item in (listing_names or ())
        if str(item or "").strip() and str(item).strip().isascii()
    ]
    listing_line = ""
    if 2 <= len(names) <= 8:
        listing_line = _LISTING_NAMES_LINE.format(names=", ".join(names))
    content: list[dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": url}} for url in urls[:3]
    ]
    content.append({"type": "text", "text": _SET_COUNT_USER.format(listing_line=listing_line)})
    return [
        {"role": "system", "content": _SET_COUNT_SYSTEM},
        {"role": "user", "content": content},
    ]


_PROP_PIECE_NAMES = frozenset(
    {
        "hanger", "hangers", "mannequin", "mannequins", "manikin", "stand",
        "stands", "rack", "racks", "display", "holder", "sticker", "stickers",
        "poster", "posters", "collage", "graphic", "graphics", "logo", "logos",
        "watermark", "prop", "props", "label", "labels", "tag", "tags", "inset",
        "insets",
    }
)


def _is_prop_piece_name(name: str) -> bool:
    """件名整体都是道具词（hanger / mannequin / sticker …）→ 不是商品件。

    只要有一个词不是道具词就保留（"phone stand" 是真商品，"display stand" 才是道具）。
    """
    import re

    words = [word for word in re.findall(r"[a-z]+", str(name or "").lower()) if word]
    return bool(words) and all(word in _PROP_PIECE_NAMES for word in words)


def parse_set_count_details(text: str) -> tuple[int, list[dict]]:
    """解析套件件数与各件信息；非法件数返回 1。

    每件返回 ``{"name": str, "x": float|None, "y": float|None}``（坐标 0-1000，
    是各件在主图上的中心，供套装清单版式画编号引线）。兼容旧格式的纯名字列表。
    件名只收 ASCII 短词（会作为短词画进图里，中文必废）；只有件名数量与件数
    一致时才采用——数量对不上说明视觉没数准，宁可按件数出图、不点名。
    """
    import json
    import re

    data = _first_json_dict(str(text or ""), ("count", "pieces"))
    if data is None:
        return 1, []
    try:
        count = max(1, min(8, int(data.get("count"))))
    except (TypeError, ValueError):
        return 1, []
    raw_pieces = data.get("pieces")
    pieces: list[dict] = []
    if isinstance(raw_pieces, list):
        for item in raw_pieces:
            if isinstance(item, dict):
                label = str(item.get("name") or "").strip()
                raw_x, raw_y = item.get("x"), item.get("y")
            else:
                label = str(item or "").strip()
                raw_x = raw_y = None
            if not label or not label.isascii():
                continue
            try:
                x = max(0.0, min(1000.0, float(raw_x)))
                y = max(0.0, min(1000.0, float(raw_y)))
            except (TypeError, ValueError):
                x = y = None
            piece = {"name": label[:40], "x": x, "y": y}
            if piece not in pieces:
                pieces.append(piece)
    # 道具名（衣架/模特/贴纸）不是商品件：视觉偶尔会把它们算进件数（实测
    # 2 件套被数成 hanger + jacket + pants + inner shirt = 4 件，角标、件清单、
    # 场景校验期望件数全部跟着错）。整名都是道具词的条目剔除；剔除后剩余的
    # 真实件数仍 ≥2 时用它校正件数；完整清单剔除后不足两件则退回单件。
    real = [item for item in pieces if not _is_prop_piece_name(item["name"])]
    if len(real) != len(pieces):
        if 2 <= len(real) < count:
            count = len(real)
        elif len(real) < 2 and len(pieces) == count:
            count = 1
        pieces = real
    if count > 1 and len(pieces) != count:
        pieces = []
    return count, (pieces if count > 1 else [])


def parse_set_count_response(text: str) -> int:
    """解析套件件数；非法返回 1（按单件处理）。"""
    return parse_set_count_details(text)[0]


_SCENE_CHECK_SYSTEM = "You verify product-set photos for e-commerce listings."

_SCENE_CHECK_USER = """Check this photo against the expected product set.
Expected: exactly {count} separate product pieces{names}.
Ignore props, background scenery, packaging used as decoration and added advertising text — they are NOT part of the set.
@@MARKINGS@@
Pass ONLY if: every expected piece appears exactly once, as the same garment/part type and silhouette, with the same main colour scheme; nothing merged or missing, and no extra product pieces were added.
Tolerate only microscopic or indistinguishable print details; preserve clear product patterns, texture and logos.
Fail if any person, model, mannequin, hand, foot or other body part is visible — the product must be shown alone.
Return ONLY JSON: {{"ok": true or false, "issue": "<short reason when not ok>"}}"""


def build_scene_check_messages(
    scene_data_url: str, set_count: int, pieces: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """场景重绘后的语义校验：按件清单判断缺件/多件/改款，比裸数件数稳。

    场景图允许环境道具，直接数件数会把道具算进去误杀正确场景；这里让模型
    按「期望件清单」核对，并明确忽略道具。
    """
    count = max(2, int(set_count or 2))
    names = [
        str(item or "").strip()
        for item in (pieces or ())
        if str(item or "").strip() and str(item).strip().isascii()
    ]
    listed = ""
    if len(names) == count:
        listed = " (" + ", ".join(names[:8]) + ")"
    return [
        {"role": "system", "content": _SCENE_CHECK_SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": scene_data_url}},
                {
                    "type": "text",
                    "text": _SCENE_CHECK_USER.format(count=count, names=listed).replace("@@MARKINGS@@", _MARKINGS_RULE) + _QC_TOLERANCE,
                },
            ],
        },
    ]


def parse_scene_check_response(text: str) -> bool | None:
    """解析场景校验结果；无法解析返回 None（调用方退回数件数硬闸）。"""
    data = _first_json_dict(str(text or ""), ("ok",))
    if data is None:
        return None
    return bool(data.get("ok"))


_PERSON_CHECK_SYSTEM = "You verify product photos for e-commerce listings."

_PERSON_CHECK_USER = """Look at this photo. Is any person, model, mannequin, face, hand, foot, arm, leg or other body part visible?
Return ONLY JSON: {{"person": true or false}}"""


def build_person_check_messages(image_data_url: str) -> list[dict[str, Any]]:
    """人像检查：画面里是否出现人/肢体（件卡/细节图禁模特用）。

    本地肤色占比分不开「米色商品」和「皮肤」，最终判据交给视觉。
    """
    return [
        {"role": "system", "content": _PERSON_CHECK_SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image_data_url}},
                {"type": "text", "text": _PERSON_CHECK_USER},
            ],
        },
    ]


def parse_person_check_response(text: str) -> bool | None:
    """解析人像检查结果；无法解析返回 None（调用方按有人处理）。"""
    data = _first_json_dict(str(text or ""), ("person",))
    if data is None:
        return None
    return bool(data.get("person"))


# 套装生活场景的环境：按品类写实（夹克套装放「工作台/台面」是错的——衣服
# 不会摊在工作台上；工具才有工作台）。未命中品类用干净的家居角落。
_SET_LIFESTYLE_SCENES: dict[str, str] = {
    "apparel_accessories": (
        "a bright modern bedroom or entryway, the pieces neatly laid out on a bed "
        "or hanging against a clean wall"
    ),
    "hand_tools": "a clean workshop bench",
    "auto_accessories": "a clean garage or driveway",
    "garden_tools": "a sunlit garden patio",
    "sports_outdoor": "an outdoor trail or a gym bench",
    "home_kitchen": "a bright kitchen countertop",
    "beauty_tools": "a clean bathroom vanity",
    "passive_tech": "a tidy modern desk",
    "office_stationery": "a clean office desk",
    "pet_supplies": "a bright home corner with a pet bed",
    "adult_games": "a cosy living-room table",
}
# 套装影棚摆法：服装用平铺/隐形模特，工具器械用整齐分组；都不是「堆在一起」。
_SET_STUDIO_PRESENTATIONS: dict[str, str] = {
    "apparel_accessories": (
        "styled as a clean flat lay, every garment fully shaped and wearable "
        "(no mannequin, no person, no body parts)"
    ),
    "hand_tools": "laid out on a clean surface, neatly spaced",
    "auto_accessories": "laid out on a clean surface, neatly spaced",
    "garden_tools": "laid out on a clean surface, neatly spaced",
    "home_kitchen": "arranged neatly on a clean surface",
    "beauty_tools": "arranged neatly on a clean surface",
}


def _set_lifestyle_scene(category_id: str) -> str:
    return _SET_LIFESTYLE_SCENES.get(
        str(category_id or "").strip().lower(), "a clean bright home interior"
    )


def _set_studio_presentation(category_id: str) -> str:
    return _SET_STUDIO_PRESENTATIONS.get(
        str(category_id or "").strip().lower(),
        "arranged as a tidy group with clear gaps between pieces",
    )


def build_set_scene_prompt(
    set_count: int,
    pieces: Sequence[str] = (),
    *,
    lifestyle: bool = False,
    category_id: str = "",
    style_template: str = "auto",
) -> str:
    """套装「场景化升级」提示词：以本地合成图为参考重绘。

    ``lifestyle=False``（默认）：干净影棚全家福（件排布清晰、无道具）。
    ``lifestyle=True``：真实生活场景实拍——环境按 ``category_id`` 选（衣服进
    卧室/玄关，工具进工作台），不再把所有品类硬塞到「工作台/台面/书桌」。

    硬约束是件数与各件的形状/颜色不得变。**参考图只提供商品本身**：本地合成
    图可能带供应商贴图（中文卖点、火焰图标、拼贴边），提示词必须显式要求
    忽略且不要复刻参考图的背景/贴图/文字，否则模型会把它们一起重画出来。
    """
    count = max(2, int(set_count or 2))
    names = [str(item or "").strip() for item in (pieces or ()) if str(item or "").strip()]
    named = ""
    if len(names) == count:
        named = f" ({', '.join(names[:8])})"
    if lifestyle:
        return (
            f"Real-life lifestyle photograph of the exact product from the reference "
            f"photos, set in {_set_lifestyle_scene(category_id)}: a natural environment "
            f"with soft daylight and only a few subtle props. Show EXACTLY {count} "
            f"separate pieces{named}, each with the same shape, colour, material and "
            "details as the reference, all pieces fully visible and clearly readable, "
            "arranged with a clear visual hierarchy (the main piece in front). The "
            "reference is a product source only: ignore and do NOT reproduce its "
            "background, collage, stickers, flame graphics, badges, inset photos or any "
            f"added text. {KEEP_ON_PRODUCT}. Do NOT add, omit, merge, restyle or redraw any piece, and do not add "
            "other products of the same kind. Photorealistic, natural shadows. No people, "
            "no models, no mannequins, no hands or body parts — only the products."
        )
    arrangement = (
        "grouped into tidy clusters"
        if count >= 6
        else "gently staggered like just unboxed"
    )
    lighting = _promo_lighting(category_id, style_template=style_template)
    return (
        f"Professional packshot photograph of the exact product from the reference "
        f"photos: {_set_studio_presentation(category_id)}. Show EXACTLY {count} "
        f"separate pieces{named}, each with the same shape, colour, material and details "
        "as the reference. Do NOT add, omit, merge, restyle or redraw any piece. "
        f"Compose the group with a clear visual hierarchy: the main piece slightly "
        f"dominant, the others a little smaller around it, {arrangement}, with clear "
        "gaps between pieces. The reference is a product source only: ignore and do NOT "
        "reproduce its background, collage, stickers, flame graphics, badges, inset "
        f"photos or any added text. {KEEP_ON_PRODUCT}. {lighting} The whole group centred with generous even "
        "empty margins on all four sides. No added text, no props, no watermark. No people, "
        "no models, no mannequins, no body parts or skin — only the products."
    )
