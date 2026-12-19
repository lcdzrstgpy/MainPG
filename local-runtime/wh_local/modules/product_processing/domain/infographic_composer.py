"""信息图版式：对标 A+ 详情页的两张 1:1 营销图。

    infographic_hero     卖点 + 利益点 + 完整商品图 + 自适应细节卡（图 A）
    infographic_details  细节清单 + 大图编号引线 + 尺寸标注（图 B）

与既有 S1-S4 骨架的区别：这两张是「多区块信息图」，不是单张照片排版。
所有文字、图标、引线仍由本地 HTML/CSS 确定性绘制，模型只负责照片层。

卖点信息图的细节卡使用调用方提供的独立近景图。
"""

from __future__ import annotations

import html
from io import BytesIO
from typing import Any, Sequence

from PIL import Image

from .detail_specs import FALLBACK_REGIONS as _FALLBACK_REGIONS

# 24×24 线性图标（Feather 风格）；内联 SVG，无外部依赖。
_ICON_PATHS: dict[str, str] = {
    "shield": '<path d="M12 3l7 3v5c0 4.4-2.9 7.4-7 9-4.1-1.6-7-4.6-7-9V6z"/>',
    "grip": (
        '<path d="M7 12V6a2 2 0 0 1 4 0v5"/>'
        '<path d="M11 11V4a2 2 0 0 1 4 0v7"/>'
        '<path d="M15 11V6a2 2 0 0 1 4 0v8a6 6 0 0 1-6 6h-2a6 6 0 0 1-6-6v-2"/>'
    ),
    "tools": (
        '<path d="M14.7 6.3a4 4 0 0 1-5.4 5.4L3 18v3h3l6.3-6.3a4 4 0 0 1 '
        '5.4-5.4l-2.3 2.3 1.4 1.4 2.3-2.3z"/>'
    ),
    "zap": '<path d="M13 2L4 14h7l-1 8 9-12h-7z"/>',
    "check": '<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>',
    "ruler": '<path d="M3 15l12-12 6 6-12 12H3z"/><path d="M8 10l2 2M11 7l2 2M5 13l2 2"/>',
    "bike": (
        '<circle cx="6" cy="17" r="3.5"/><circle cx="18" cy="17" r="3.5"/>'
        '<path d="M6 17l4-6h5l3 6M10 11l-2-3h3"/>'
    ),
    "tree": '<path d="M12 3l5 7h-3l4 5H6l4-5H7z"/><path d="M12 15v6"/>',
    "home": '<path d="M3 11l9-8 9 8"/><path d="M5 10v11h14V10"/>',
    "droplet": '<path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z"/>',
    "wrench": (
        '<path d="M21 4a5 5 0 0 1-6.7 6.7L6 19l-3 1 1-3 8.3-8.3A5 5 0 0 1 '
        '19 3l-3 3 2 2z"/>'
    ),
    "gear": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/>'
    ),
    "feather": (
        '<path d="M19 5c-4-2-9 1-9.5 6l-1 4.5 4.5-1c5-0.5 8-5.5 6-9.5z"/>'
        '<path d="M7 17l6-6"/>'
    ),
    "star": '<path d="M12 3l2.5 5.5L20 9.5l-4 4 1 5.5-5-2.8-5 2.8 1-5.5-4-4 5.5-1z"/>',
}

_CASE_ICONS = ("wrench", "home", "bike", "tree")
_HERO_LAYOUTS = ("vertical", "copy-left", "title-top")


def icon_svg(name: str, color: str, size: int, stroke_width: float = 1.8) -> str:
    """返回内联 SVG 图标；未知名称回落到对勾。"""

    path = _ICON_PATHS.get(str(name or ""), _ICON_PATHS["check"])
    return (
        f'<svg viewBox="0 0 24 24" width="{int(size)}" height="{int(size)}" fill="none" '
        f'stroke="{color}" stroke-width="{stroke_width}" stroke-linecap="round" '
        f'stroke-linejoin="round">{path}</svg>'
    )


def _escape(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def _data_url(content: bytes) -> str:
    import base64

    return "data:image/jpeg;base64," + base64.b64encode(bytes(content or b"")).decode()


def _tighten_hero(content: bytes, keep: float = 0.045) -> bytes:
    """显示前把 hero 裁到商品内容包围盒（四周留 keep 边）。

    AI 影棚图/合成图常带大量留白，contain 排版后商品显得很小（用户点名
    「商品太小」）。只裁背景不动商品；bbox 覆盖整幅或裁不出来就原样返回。
    引线坐标绑定原图的版式（清单/细节标注）不要调用本函数。
    """
    try:
        from PIL import Image  # noqa: PLC0415

        from .premium_composer import content_bbox_ratios  # noqa: PLC0415

        ratios = content_bbox_ratios(content)
        if not ratios:
            return content
        left, top, right, bottom = ratios
        if (right - left) >= 0.94 and (bottom - top) >= 0.94:
            return content
        with Image.open(BytesIO(bytes(content or b""))) as opened:
            image = opened.convert("RGB")
        width, height = image.size
        box = (
            max(0, int((left - keep) * width)),
            max(0, int((top - keep) * height)),
            min(width, int((right + keep) * width)),
            min(height, int((bottom + keep) * height)),
        )
        buffer = BytesIO()
        image.crop(box).save(buffer, format="JPEG", quality=92)
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 - 收紧失败用原图
        return content


def _edge_tint(content: bytes, fallback: str = "#f3eee5") -> str:
    """取图片边缘主色：contain 留白用同色铺台面，看不出图片矩形边界。

    白底 hero 直接铺页面会露出硬白块，模糊回声又有亮度差接缝；采样边缘色
    是最稳的「无台面」做法，白底/场景/抠图合成图都适用。
    """
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(BytesIO(bytes(content or b""))) as opened:
            small = opened.convert("RGB").resize((16, 16), Image.BILINEAR)
        pixels = list(small.getdata())
        # 只采四角 2×2：边缘整圈会扫到商品/阴影（收紧图的商品常顶到边），
        # 角上几乎总是纯背景，台面色才和照片的留白一致。
        corners = (
            (0, 0), (0, 1), (1, 0), (1, 1),
            (0, 14), (0, 15), (1, 14), (1, 15),
            (14, 0), (14, 1), (15, 0), (15, 1),
            (14, 14), (14, 15), (15, 14), (15, 15),
        )
        edge = [pixels[row * 16 + col] for row, col in corners]
        red = sum(p[0] for p in edge) // len(edge)
        green = sum(p[1] for p in edge) // len(edge)
        blue = sum(p[2] for p in edge) // len(edge)
        return f"#{red:02x}{green:02x}{blue:02x}"
    except Exception:  # noqa: BLE001 - 采样失败用通用暖底
        return fallback


def crop_region(content: bytes, box: tuple[float, float, float, float]) -> bytes:
    """按归一化坐标从 hero 裁一块 JPEG（场景卡占位用）。"""

    with Image.open(BytesIO(bytes(content or b""))) as opened:
        image = opened.convert("RGB")
    width, height = image.size
    x0, y0, x1, y1 = box
    left = max(0, min(width - 1, int(round(width * x0))))
    top = max(0, min(height - 1, int(round(height * y0))))
    right = max(left + 1, min(width, int(round(width * x1))))
    bottom = max(top + 1, min(height, int(round(height * y1))))
    buffer = BytesIO()
    image.crop((left, top, right, bottom)).save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def _headline_html(headline: str) -> str:
    """标题分两行，最后一行用强调色（对标样图的白+橙层级）。"""

    words = str(headline or "").strip().split()
    if not words:
        words = ["Product"]
    if len(words) >= 4:
        cut = max(1, len(words) // 2)
        lines = [" ".join(words[:cut]), " ".join(words[cut:])]
    else:
        lines = [" ".join(words)]
    if len(lines) == 1:
        return _escape(lines[0])
    return f"{_escape(lines[0])}<br><span>{_escape(lines[1])}</span>"


def _benefit_labels(
    copy: Any, details: Sequence[tuple[bytes, str]]
) -> list[str]:
    labels = [str(item or "").strip() for item in (getattr(copy, "bullets", []) or [])]
    labels = [item for item in labels if item]
    if len(labels) < 3:
        extra = [str(label or "").strip() for _content, label in details]
        labels.extend(item for item in extra if item and item not in labels)
    return labels[:3]


# ---------------------------------------------------------------------------
# 内容模块（同模板自动换内容）：模板骨架不变，按商品种子从真实卖点词里
# 筛选「规格/材质」与「适用场景」，让信息图每次搭配不同内容块。
# 只筛选、不编造：词表命不中就不出该模块。
# ---------------------------------------------------------------------------

_SPEC_WORDS = (
    "steel", "stainless", "leather", "cotton", "wood", "metal", "plastic",
    "aluminum", "aluminium", "silicone", "glass", "ceramic", "fabric", "mesh",
    "rubber", "abs", "pu", "nylon", "polyester", "wool", "bamboo",
)
_SPEC_UNITS = ("cm", "mm", "inch", " oz", " ml", " lb", " kg", " ft", "size", "pack")
_USE_WORDS = (
    "home", "office", "outdoor", "indoor", "travel", "garden", "car", "kitchen",
    "gym", "camping", "beach", "school", "workshop", "garage", "patio", "rv",
    "daily", "work",
)


def _short_label(text: Any, limit: int = 22) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[:limit].rsplit(" ", 1)[0].rstrip(" ,") + "…"


def _spec_labels(copy: Any, limit: int = 2) -> list[str]:
    """卖点里带数字/单位/材质词的短词：作为规格标签（不编造，只筛选）。"""

    labels: list[str] = []
    for item in (getattr(copy, "bullets", None) or []):
        text = str(item or "").strip()
        low = text.lower()
        if not text:
            continue
        if (
            any(char.isdigit() for char in text)
            or any(word in low for word in _SPEC_WORDS)
            or any(unit in low for unit in _SPEC_UNITS)
        ):
            labels.append(_short_label(text))
    return list(dict.fromkeys(labels))[:limit]


def _use_labels(copy: Any, limit: int = 3) -> list[str]:
    """卖点里的适用场景短词：作为场景标签条（不编造，只筛选）。"""

    labels: list[str] = []
    for item in (getattr(copy, "bullets", None) or []):
        text = str(item or "").strip()
        low = text.lower()
        if text and any(word in low for word in _USE_WORDS):
            labels.append(_short_label(text))
    return list(dict.fromkeys(labels))[:limit]


def _hero_module_html(copy: Any, seed: int) -> tuple[str, str]:
    """信息图 A 的内容模块：规格标签 / 场景标签（按可用内容+种子轮换）。

    只用真实文案派生的短词，不写死口径句——曾兜底过「Everything included /
    Sold separately」对比条，那是套装口径，单品图上是错的（用户明确指出）。
    两种短词都没有就不放模块，下面的利益点行已经承担卖点展示。
    """

    specs = _spec_labels(copy)
    uses = _use_labels(copy)
    pool: list[str] = []
    if specs:
        pool.append("specs")
    if uses:
        pool.append("use")
    if not pool:
        return "", ""
    module = pool[int(seed or 0) % len(pool)]
    if module == "specs":
        chips = "".join(f'<span class="mod-chip">{_escape(label)}</span>' for label in specs)
        return (
            f'<div class="mod mod-specs"><span class="mod-cap">Specs</span>{chips}</div>',
            "specs",
        )
    chips = "".join(f'<span class="mod-chip">{_escape(label)}</span>' for label in uses)
    return (
        f'<div class="mod mod-use"><span class="mod-cap">For</span>{chips}</div>',
        "use",
    )


def _details_module_html(
    details: Sequence[tuple[bytes, str]], copy: Any, seed: int
) -> tuple[str, str]:
    """信息图 B 的内容模块：圆镜放大 / 规格胶囊 / 场景条。

    可用性优先：没有真实细节图不出圆镜；没有规格/场景词就不出对应模块；
    最后按商品种子在可用模块里轮换，同一模板内容组合不重样。
    """

    specs = _spec_labels(copy)
    uses = _use_labels(copy)
    pool: list[str] = []
    if details:
        pool.append("lens")
    if specs:
        pool.append("specs")
    if len(uses) >= 2:
        pool.append("use")
    if not pool:
        return "", ""
    module = pool[int(seed or 0) % len(pool)]
    if module == "lens":
        cards = "".join(
            f'<div class="detail-proof"><img src="{_data_url(content)}" alt="">'
            f'<span>{_escape(_short_label(label, 18))}</span></div>'
            for content, label in details[:3]
        )
        return f'<div class="detail-proofs count-{min(3, len(details))}">{cards}</div>', "lens"
    if module == "specs":
        chips = "".join(f'<span class="pchip">{_escape(label)}</span>' for label in specs)
        return f'<div class="pspecs">{chips}</div>', "specs"
    items = "<i></i>".join(f"<span>{_escape(label)}</span>" for label in uses)
    return f'<div class="puse">{items}</div>', "use"


def _cards(
    details: Sequence[tuple[bytes, str]],
    hero: bytes,
    copy: Any,
) -> list[tuple[bytes, str, str]]:
    """场景卡：按输入顺序保留最多三张有图、有标签的真实细节。"""

    cards: list[tuple[bytes, str, str]] = []
    for content, label in details:
        title = str(label or "").strip()
        if content and title:
            cards.append((content, title, ""))
            if len(cards) == 3:
                break
    return cards


def _benefits_html(
    copy: Any,
    details: Sequence[tuple[bytes, str]],
    *,
    icon_style: str = "line",
) -> str:
    from .premium_composer import icon_name_for_label  # noqa: PLC0415

    labels = _benefit_labels(copy, details)
    rows = []
    for index, label in enumerate(labels):
        # 图标跟卖点语义走（齿轮=耐用、羽毛=轻便…），不再按序号轮换。
        icon = icon_name_for_label(label, index)
        suffix = f" icon-{icon_style}" if icon_style != "line" else ""
        rows.append(
            f'<div class="benefit"><div class="bic{suffix}">'
            f'{icon_svg(icon, "var(--mark-text)", 34)}</div>'
            f'<b>{_escape(label)}</b></div>'
        )
    return "".join(rows)


def _cards_html(
    cards: Sequence[tuple[bytes, str, str]], size: int, *, icon_style: str = "line"
) -> str:
    rows = []
    for index, (content, title, caption) in enumerate(cards):
        icon = _CASE_ICONS[index % len(_CASE_ICONS)]
        caption_html = f"<span>{_escape(caption)}</span>" if caption else ""
        suffix = f" icon-{icon_style}" if icon_style != "line" else ""
        rows.append(
            f'<div class="case"><img src="{_data_url(content)}" alt="">'
            f'<div class="case-badge{suffix}">{icon_svg(icon, "var(--mark-text)", max(1, round(size * 0.016)))}</div>'
            f'<div class="case-cap"><b data-max-height="{size * 0.040:.0f}" '
            f'data-min-height="{size * 0.011:.0f}">{_escape(title)}</b>{caption_html}</div></div>'
        )
    return "".join(rows)


def _details_html(details: Sequence[tuple[bytes, str]]) -> str:
    rows = []
    for index, (content, label) in enumerate(details[:8]):
        rows.append(
            f'<div class="drow"><div class="dthumb"><img src="{_data_url(content)}" alt=""></div>'
            f'<div class="dcopy"><b>{_escape(label)}</b></div>'
            f'<span class="dnum">{index + 1}</span></div>'
        )
    return "".join(rows)


def _text_detail_rows(copy: Any) -> str:
    """没有真实细节图时的文本清单：编号 + 卖点短词。

    仍然属于「细节标注」版式（左侧清单 + 右侧主图），但不再复用卖点信息图，
    避免两个版式输出同一张画面。
    """

    labels = [
        str(item or "").strip()
        for item in (getattr(copy, "bullets", ()) or ())
        if str(item or "").strip()
    ][:5]
    if not labels:
        return ""
    return "".join(
        f'<div class="drow is-text"><span class="didx">{index:02d}</span>'
        f'<div class="dcopy"><b>{_escape(label)}</b></div></div>'
        for index, label in enumerate(labels, start=1)
    )


def _callout_svg(
    parts: Sequence[dict],
    *,
    size: int,
    accent: str,
    accent_light: str,
    mark_text: str = "#ffffff",
    line: str = "#ffffff",
    icon_style: str = "line",
) -> str:
    """编号引线：商品上的圆点 → 右侧编号圆。全部按 size 等比换算。"""

    if not parts:
        return ""
    # 与 .pane 的 CSS 矩形一致（contain 方图落位计算用同一组值）。
    pane_left = 0.365 * size
    pane_top = 0.08 * size
    pane_width = 0.595 * size
    pane_height = 0.84 * size
    side = min(pane_width, pane_height)
    offset_x = pane_left + (pane_width - side) / 2
    offset_y = pane_top + (pane_height - side) / 2
    label_x = 0.945 * size
    stroke = max(1.0, size * 0.0026)
    dot_r = size * 0.008
    num_r = size * 0.021
    entries: list[tuple[int, float, float]] = []
    for index, part in enumerate(list(parts)[:8]):
        try:
            x = float(part.get("x")) / 1000.0
            y = float(part.get("y")) / 1000.0
        except (TypeError, ValueError):
            continue
        entries.append((index, offset_x + x * side, offset_y + y * side))
    # 编号按原顺序；右侧槽位按部位的实际高度排序分配，引线不会互相交叉。
    # 槽距自适应：件多时压缩间距但不越出画布（8 件也全部有编号）。
    slot_step = min(0.14, 0.72 / max(1, len(entries) - 1)) if len(entries) > 1 else 0.14
    slot_order = sorted(range(len(entries)), key=lambda item: entries[item][2])
    marks: list[str] = []
    for slot_index, entry_index in enumerate(slot_order):
        number, px, py = entries[entry_index]
        slot_y = 0.16 * size + slot_index * slot_step * size
        elbow_x = label_x - num_r * 3.4
        marker_shape = (
            f'<rect x="{label_x - num_r:.1f}" y="{slot_y - num_r:.1f}" width="{num_r * 2:.1f}" '
            f'height="{num_r * 2:.1f}" rx="{num_r * 0.25:.1f}" fill="{accent}"/>'
            if icon_style == "solid"
            else f'<circle cx="{label_x:.1f}" cy="{slot_y:.1f}" r="{num_r:.1f}" fill="{accent}"/>'
        )
        marks.append(
            f'<path d="M{px:.1f},{py:.1f} L{elbow_x:.1f},{slot_y:.1f} L{label_x - num_r:.1f},{slot_y:.1f}" '
            f'fill="none" stroke="{line if icon_style == "line" else accent}" stroke-width="{stroke:.2f}" opacity=".92"/>'
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{dot_r:.1f}" fill="{accent_light}"/>'
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{dot_r * 2.1:.1f}" fill="none" '
            f'stroke="{accent_light}" stroke-width="{stroke:.2f}" opacity=".55"/>'
            f'{marker_shape}'
            f'<text x="{label_x:.1f}" y="{slot_y:.1f}" text-anchor="middle" '
            f'dominant-baseline="central" font-size="{size * 0.024:.1f}" font-weight="800" '
            f'fill="{mark_text}">{number + 1}</text>'
        )
    return (
        f'<svg viewBox="0 0 {int(size)} {int(size)}" width="{int(size)}" height="{int(size)}" '
        f'style="position:absolute;inset:0;pointer-events:none;z-index:3">{"".join(marks)}</svg>'
    )


def _hero_document(
    *,
    hero: bytes,
    copy: Any,
    details: Sequence[tuple[bytes, str]],
    category_id: str,
    size: int,
    style_template: str = "auto",
    variant_seed: int = 0,
    visual_design: dict[str, Any] | None = None,
) -> str:
    from .html_composer import _promo_palette, _visual_design_values, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template, style_is_bright  # noqa: PLC0415

    palette = _promo_palette(category_id, hero)
    head_font, body_font = font_pair(category_id)
    # 共通模板优先：工具也能选亮色，包袋也能选暗色；auto 才按品类回落。
    style = resolve_style_template(style_template, category_id)
    bright = style_is_bright(style)
    page = "#ffffff" if style == "white" else ("#f4efe6" if bright else "#f7f5f1")
    stage_bg = "linear-gradient(155deg,#ffffff 0%,#f8f7f4 62%,#f0eee9 100%)"
    ink = "#1f2328"
    sub_ink = "rgba(31,35,40,.78)"
    highlight_ink = "var(--acc2)"
    grain = "rgba(31,35,40,.025)"
    h1_shadow = "0 6px 22px rgba(255,255,255,.30)"
    case_bg = "#ffffff"
    cap_bg = "rgba(255,255,255,.95)"
    case_shadow = "0 14px 32px rgba(60,48,32,.16)"
    chip_bg = "rgba(255,255,255,.72)"
    chip_border = "rgba(31,35,40,.14)"
    design_palette = {
        **palette,
        "page": page, "text": ink, "muted": sub_ink,
        "accent_light": palette["light"], "card_fill": chip_bg,
        "card_border": chip_border, "line": chip_border, "mark_text": "#ffffff",
    }
    palette, (head_font, body_font), icon_style, _ = _visual_design_values(
        visual_design, palette_defaults=design_palette, fonts=(head_font, body_font)
    )
    accent = palette["accent"]
    accent_dark = palette["dark"]
    accent_light = palette["accent_light"]
    page = palette["page"]
    ink = palette["text"]
    sub_ink = palette["muted"]
    chip_bg = palette["card_fill"]
    chip_border = palette["card_border"]
    case_border = chip_border if chip_border != design_palette["card_border"] else "var(--acc)"
    if visual_design:
        stage_bg = page
        case_bg = chip_bg
        cap_bg = chip_bg
    from .html_composer import studio_product_cutout  # noqa: PLC0415

    hero_bg = "#f2f0eb"
    try:
        foreground = studio_product_cutout(hero)
    except (OSError, ValueError, RuntimeError):
        foreground = None
    hero_photo = foreground or hero
    photo_url = _data_url(hero_photo)
    if foreground:
        photo_url = photo_url.replace("image/jpeg", "image/png", 1)
    cards = _cards(details, hero, copy)
    benefits = _benefits_html(copy, [(content, title) for content, title, _caption in cards], icon_style=icon_style)
    module_html, _module_name = _hero_module_html(copy, variant_seed)
    headline = _headline_html(getattr(copy, "headline", ""))
    if headline and "<span>" not in headline:
        headline = f"<span>{headline}</span>"
    subline = _escape(getattr(copy, "subline", ""))
    subline_html = (
        f'<p class="sub" data-max-height="{size * 0.07:.0f}" '
        f'data-min-height="{size * 0.013:.0f}">{subline}</p>'
        if subline
        else ""
    )
    card_count = len(cards)
    layout = _HERO_LAYOUTS[int(variant_seed or 0) % len(_HERO_LAYOUTS)]
    title_at_top = layout == "title-top"
    case_class = "cases is-band is-single" if card_count == 1 else "cases is-band"
    cases_html = (
        f'<div class="{case_class}">{_cards_html(cards, size, icon_style=icon_style)}</div>' if cards else ""
    )
    title_html = (
        '<div class="kicker">Premium Details</div>'
        f'<h1 data-max-height="{size * 0.18:.0f}" data-min-height="{size * 0.026:.0f}">{headline}</h1>'
        f"{subline_html}"
    )
    highlights_html = (
        '<div class="ribbon"><b>Product Highlights</b></div>'
        f"{module_html}<div class=\"benefits\">{benefits}</div>{cases_html}"
    )
    hero_html = f'<div class="hero-pane{' has-cutout' if foreground else ''}"><img src="{photo_url}" alt=""></div>'
    if layout == "title-top":
        composition_html = (
            f'<div class="title-top"><div class="title-group">{title_html}</div></div>{hero_html}'
            f'<div class="bottom-highlights">{highlights_html}</div>'
        )
    elif layout == "copy-left":
        composition_html = (
            f'<div class="left-copy{' has-cases' if cards else ''}">'
            f'<div class="title-group">{title_html}</div>{highlights_html}</div>'
            f'<div class="right-hero">{hero_html}</div>'
        )
    else:
        composition_html = (
            f'{hero_html}<div class="left{' has-cases' if cards else ''}">'
            f'{title_html}{highlights_html}</div>'
        )
    layout_css = ""
    if layout == "title-top":
        layout_css = f"""
.title-top{{position:absolute;left:5%;right:5%;top:3%;height:17%;z-index:2}}
.title-top .kicker{{font-family:{body_font};font-size:{size * .011}px;letter-spacing:{size * .0025}px;color:{highlight_ink};font-weight:800;text-transform:uppercase;margin-bottom:{size * .004}px}}
.title-top h1{{font-size:{size * .030}px;line-height:.98;text-transform:uppercase;font-style:italic;overflow-wrap:anywhere}}
.title-top h1 span{{color:{highlight_ink}}}
.title-top .sub{{margin-top:{size * .004}px;font-family:{body_font};font-size:{size * .0105}px;line-height:1.2;color:{sub_ink};max-width:96%;overflow-wrap:anywhere}}
.stage.layout-title-top .hero-pane{{left:4%;right:4%;top:21%;height:39%}}
.bottom-highlights{{position:absolute;left:5%;right:5%;top:62%;bottom:3%;display:flex;flex-direction:column;z-index:2;min-height:0}}
.bottom-highlights .ribbon{{flex:0 0 {size * .028}px;margin-top:{size * .006}px}}
.bottom-highlights .benefits{{flex:0 0 auto}}
.bottom-highlights .cases{{flex:1 1 0;min-height:0;display:grid;margin-top:{size * .010}px;grid-template-columns:repeat({max(1,card_count)},minmax(0,1fr));grid-template-rows:minmax(0,1fr);gap:{size * .012}px}}
.bottom-highlights .cases.is-single .case{{width:min(100%,{size * .34}px);justify-self:center}}
"""
    elif layout == "copy-left":
        layout_css = f"""
.left-copy{{position:absolute;left:4%;top:4%;bottom:4%;width:39%;display:flex;flex-direction:column;z-index:2;min-height:0}}
.left-copy .kicker{{font-family:{body_font};font-size:{size * .011}px;letter-spacing:{size * .0025}px;color:{highlight_ink};font-weight:800;text-transform:uppercase;margin-bottom:{size * .004}px}}
.left-copy h1{{font-size:{size * .030}px;line-height:.98;text-transform:uppercase;font-style:italic;overflow-wrap:anywhere}}
.left-copy h1 span{{color:{highlight_ink}}}
.left-copy .sub{{margin-top:{size * .004}px;font-family:{body_font};font-size:{size * .0105}px;line-height:1.2;color:{sub_ink};max-width:96%;overflow-wrap:anywhere}}
.left-copy .ribbon{{flex:0 0 {size * .028}px;margin-top:{size * .010}px}}
.left-copy .benefits{{display:flex;flex-direction:column;gap:{size * .008}px;margin-top:{size * .010}px}}
.left-copy .benefit{{align-items:center}}
.left-copy .cases{{flex:1 1 0;min-height:0;display:grid;margin-top:{size * .012}px;grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:minmax(0,1fr);gap:{size * .008}px}}
.left-copy .case{{min-height:0}}
.right-hero{{position:absolute;left:45%;right:4%;top:4%;bottom:4%;z-index:1}}
.right-hero .hero-pane{{position:absolute;inset:0;width:100%;height:100%;padding:1%;border-radius:{size * .018}px;overflow:hidden;background:{hero_bg};box-shadow:0 18px 42px rgba(60,48,32,.14)}}
"""
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{size}px;height:{size}px;overflow:hidden;background:{page}}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden;
  font-family:{head_font};color:{ink};--acc:{accent};--acc2:{accent_dark};--acc-light:{accent_light};--mark-text:{palette['mark_text']};--line:{palette['line']};background:{stage_bg}}}
.glow{{position:absolute;inset:0;background:
  radial-gradient(70% 50% at 84% 8%,var(--acc-light),transparent 62%);opacity:{'.07' if bright else '.18'}}}
.grain{{position:absolute;inset:0;pointer-events:none;z-index:1;background:
  repeating-linear-gradient(115deg,{grain} 0 2px,transparent 2px 30px)}}
.hero-pane{{position:absolute;left:4%;right:4%;top:3%;height:{49 if cards else 55}%;
  border-radius:{size * 0.018}px;padding:1%;overflow:hidden;
  background:{hero_bg};box-shadow:0 18px 42px rgba(60,48,32,.14)}}
.hero-pane::before{{content:"";position:absolute;inset:0;
  background:radial-gradient(ellipse at 50% 38%,#ffffff 0%,#f7f5f0 65%,#eeece6 100%)}}
.hero-pane img{{position:relative;display:block;width:100%;height:100%;object-fit:contain}}
.hero-pane.has-cutout img{{filter:drop-shadow(0 {size * .018}px {size * .018}px rgba(28,30,34,.20))}}
.left{{position:absolute;left:5%;right:5%;top:{53 if cards else 58}%;bottom:3%;display:flex;flex-direction:column;z-index:2}}
.left.has-cases > :not(.mod){{flex-shrink:0}}
.kicker{{font-family:{body_font};font-size:{size * 0.011}px;letter-spacing:{size * 0.0025}px;
  color:{highlight_ink};font-weight:800;text-transform:uppercase;margin-bottom:{size * 0.004}px}}
h1{{font-size:{size * 0.030}px;line-height:.98;letter-spacing:0;text-transform:uppercase;
  font-style:italic;overflow-wrap:anywhere}}
h1 span{{color:{highlight_ink}}}
.sub{{margin-top:{size * 0.004}px;font-family:{body_font};font-size:{size * 0.0105}px;
  line-height:1.2;color:{sub_ink};max-width:96%;overflow-wrap:anywhere}}
.ribbon{{margin-top:{size * 0.008}px;width:100%;height:{size * 0.028}px;
  background:linear-gradient(90deg,var(--acc),var(--acc2));display:flex;align-items:center;
  padding-left:{size * 0.014}px;border-radius:{size * 0.004}px}}
.ribbon b{{font-family:{body_font};font-size:{size * 0.012}px;
  letter-spacing:1.5px;text-transform:uppercase;color:var(--mark-text)}}
/* 内容模块：按商品种子自动换（规格标签 / 场景标签），模板骨架不变。 */
.mod{{position:absolute;right:0;top:0;display:flex;align-items:center;gap:{size * 0.006}px;
  max-width:60%;overflow:hidden}}
.mod-cap{{font-family:{body_font};font-size:{size * 0.009}px;font-weight:800;
  letter-spacing:1px;text-transform:uppercase;color:var(--acc)}}
.mod-chip{{font-family:{body_font};font-size:{size * 0.0085}px;font-weight:700;
  letter-spacing:0;text-transform:uppercase;color:{ink};white-space:nowrap;overflow:hidden;
  padding:{size * 0.004}px {size * 0.008}px;border-radius:99px;
  border:1px solid {chip_border};background:{chip_bg}}}
.benefits{{margin-top:{size * 0.009}px;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));
  gap:{size * 0.012}px;min-height:0}}
.benefit{{display:flex;align-items:flex-start;gap:{size * 0.007}px;min-width:0}}
.bic{{width:{size * 0.025}px;height:{size * 0.025}px;flex:0 0 {size * 0.025}px;
  border-radius:50%;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(160deg,var(--acc),var(--acc2))}}
.bic svg{{width:68%;height:68%}}
.bic{{color:var(--mark-text)}}
.bic.icon-solid svg,.bic.icon-filled svg{{fill:currentColor;stroke:currentColor}}
.bic.icon-solid{{border-radius:4px}}
.bic.icon-filled{{border-radius:50%}}
.benefit b{{font-size:{size * 0.0105}px;line-height:1.15;text-transform:uppercase;
  letter-spacing:0;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;
  overflow:hidden;overflow-wrap:anywhere}}
.left.has-cases > .cases{{flex:1 1 0;min-height:0;display:grid;margin-top:{size * 0.014}px;
  grid-template-columns:repeat({max(1, card_count)},minmax(0,1fr));grid-template-rows:minmax(0,1fr);
  gap:{size * 0.012}px}}
.cases.is-single .case{{width:min(100%,{size * 0.34}px);justify-self:center}}
.case{{position:relative;min-width:0;min-height:0;display:grid;grid-template-rows:minmax(0,1fr) auto;
  border:1.5px solid {case_border};border-radius:{size * 0.008}px;
  overflow:hidden;background:{case_bg};box-shadow:{case_shadow}}}
.case img{{width:100%;height:100%;object-fit:contain;display:block}}
.case-badge{{position:absolute;left:{size * 0.006}px;top:{size * 0.006}px;
  width:{size * 0.022}px;height:{size * 0.022}px;border-radius:50%;
  background:var(--acc2);color:var(--mark-text);display:flex;align-items:center;justify-content:center}}
.case-badge.icon-solid{{border-radius:4px}}
.case-badge.icon-filled{{border-radius:2px}}
.case-badge svg{{width:65%;height:65%}}
.case-cap{{padding:{size * 0.006}px {size * 0.007}px;
  background:{cap_bg};color:{ink}}}
.case-cap b,.case-cap span{{display:block;font-size:{size * 0.009}px;line-height:1.08;
  text-transform:uppercase;letter-spacing:0;overflow-wrap:anywhere}}
{layout_css}
.stage.layout-title-top .hero-pane{{top:21%;height:39%}}
.title-top .title-group{{position:absolute;left:0;right:0;top:3%;height:16%}}
.title-top .kicker{{font-family:{body_font};font-size:{size * .011}px;letter-spacing:{size * .0025}px;color:{highlight_ink};font-weight:800;text-transform:uppercase;margin-bottom:{size * .004}px}}
.title-top h1{{font-size:{size * .030}px;line-height:.98;text-transform:uppercase;font-style:italic;overflow-wrap:anywhere}}
.title-top h1 span{{color:{highlight_ink}}}
.title-top .sub{{margin-top:{size * .004}px;font-family:{body_font};font-size:{size * .0105}px;line-height:1.2;color:{sub_ink};max-width:96%;overflow-wrap:anywhere}}
.bottom-highlights .mod{{position:relative;right:auto;top:auto;max-width:100%;margin-top:{size * .004}px}}
.bottom-highlights .benefits{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin-top:{size * .009}px}}
.bottom-highlights .cases{{display:grid;grid-template-columns:repeat({max(1,card_count)},minmax(0,1fr));grid-template-rows:minmax(0,1fr);margin-top:{size * .010}px}}
.bottom-highlights .cases.is-single .case{{width:min(100%,{size * .34}px);justify-self:center}}
.stage.layout-copy-left .left-copy.has-cases > :not(.mod):not(.cases){{flex-shrink:0}}
.stage.layout-copy-left .left-copy .cases{{flex:1 1 0;min-height:0}}
.stage.layout-copy-left .right-hero .hero-pane{{left:0;right:0;top:0;width:100%;height:100%}}
.stage.layout-copy-left .benefits{{display:flex;flex-direction:column;gap:{size * .008}px}}
.stage.layout-copy-left .benefit{{align-items:center}}
.stage.layout-copy-left .cases{{grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:minmax(0,1fr);gap:{size * .008}px}}
.stage.layout-copy-left .mod{{position:relative;right:auto;top:auto;max-width:100%;margin-top:{size * .008}px}}
</style></head><body><div class="stage layout-{layout}">
<div class="glow"></div>
<div class="grain"></div>
{composition_html}
</div></body></html>"""


def _scene_caption(copy: Any) -> str:
    """使用场景图底部短词：只从真实文案派生（场景词优先，退卖点短词），没有就不出字。"""
    uses = _use_labels(copy, limit=1)
    if uses:
        return uses[0]
    bullets = [str(item or "").strip() for item in (getattr(copy, "bullets", None) or [])]
    words = [_short_label(item, 24) for item in bullets if item][:1]
    return words[0] if words else ""


def _scene_document(
    *,
    hero: bytes,
    copy: Any,
    category_id: str,
    size: int,
    style_template: str = "auto",
    contain: bool = False,
    visual_design: dict[str, Any] | None = None,
) -> str:
    """「使用场景图」（历史 kind=infographic_details）：满幅生活场景 + 底部一句短词。

    与「卖点场景」（标题+亮点+利益点+细节卡）完全不同构：整幅就是照片，
    底部用短标题和已有场景词补足使用信息，照片保留满幅。
    """
    from .html_composer import _promo_palette, _visual_design_values, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template, style_is_bright  # noqa: PLC0415

    palette = _promo_palette(category_id, hero)
    _head_font, body_font = font_pair(category_id)
    style = resolve_style_template(style_template, category_id)
    bright = style_is_bright(style)
    design_palette = {
        **palette,
        "accent_light": palette["light"],
        "page": "#f4efe6" if bright else "#08090b",
        "text": "#fff", "muted": "rgba(255,255,255,.86)",
        "card_fill": "rgba(14,12,9,.40)", "card_border": "rgba(255,255,255,.16)",
        "line": palette["accent"], "mark_text": "#fff",
    }
    palette, (_head_font, body_font), _, _ = _visual_design_values(
        visual_design, palette_defaults=design_palette, fonts=(_head_font, body_font)
    )
    accent = palette["accent"]
    bright = style_is_bright(style)
    caption = _scene_caption(copy)
    # 电影感：底部羽化压暗托字 + 轻微四周暗角，画面中部保持通透。
    scrim = (
        "linear-gradient(0deg,rgba(20,18,14,.62) 0%,rgba(20,18,14,.28) 38%,rgba(20,18,14,0) 72%)"
        if bright
        else "linear-gradient(0deg,rgba(5,6,8,.70) 0%,rgba(5,6,8,.32) 38%,rgba(5,6,8,0) 72%)"
    )
    vignette = (
        "radial-gradient(120% 92% at 50% 44%, transparent 56%, rgba(20,16,10,.16) 100%)"
        if bright
        else "radial-gradient(120% 92% at 50% 44%, transparent 56%, rgba(0,0,0,.24) 100%)"
    )
    headline = str(getattr(copy, "headline", "") or "").strip()
    caption = caption or _short_label(getattr(copy, "subline", ""), 36)
    title = _short_label(headline, 54)
    if title.casefold() == caption.casefold():
        title = ""
    cap_html = (
        '<div class="cap"><i></i><div>'
        + (f'<h1>{_escape(title)}</h1>' if title else "")
        + (f'<b>{_escape(caption)}</b>' if caption else "")
        + '</div></div>'
    ) if caption else ""
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;padding:0;background:#000}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden}}
.bg{{position:absolute;inset:0;width:100%;height:100%;object-fit:{'contain' if contain else 'cover'};display:block}}
.scrim{{position:absolute;inset:0;background:{scrim},{vignette}}}
.cap{{position:absolute;left:6%;bottom:6.5%;display:flex;align-items:center;
  gap:{size * 0.014:.0f}px;max-width:88%;padding:{size * 0.012:.0f}px {size * 0.022:.0f}px;
  border-radius:{size * 0.012:.0f}px;background:rgba(14,12,9,.40);
  backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border:1px solid rgba(255,255,255,.16);
  box-shadow:0 {size * 0.008:.0f}px {size * 0.022:.0f}px rgba(0,0,0,.28)}}
.cap i{{width:{size * 0.006:.0f}px;height:{size * 0.030:.0f}px;background:{accent};
  border-radius:99px;flex:0 0 auto}}
.cap h1{{margin:0 0 {size * 0.004:.0f}px;font-family:{_head_font};font-size:{size * 0.038:.0f}px;
  line-height:1.05;color:#fff;text-wrap:balance}}
.cap b{{font-family:{body_font};font-size:{size * 0.021:.0f}px;font-weight:800;
  letter-spacing:2.4px;text-transform:uppercase;color:#fff;line-height:1.2;
  text-shadow:0 {size * 0.004:.0f}px {size * 0.012:.0f}px rgba(0,0,0,.55);
  overflow-wrap:anywhere}}
</style></head><body><div class="stage">
<img class="bg" src="{_data_url(hero)}" alt="">
<div class="scrim"></div>
{cap_html}
</div></body></html>"""


def _details_document(
    *,
    hero: bytes,
    copy: Any,
    details: Sequence[tuple[bytes, str]],
    callout_parts: Sequence[dict],
    category_id: str,
    size: int,
    style_template: str = "auto",
    kind: str = "infographic_details",
    badge: str = "",
    variant_seed: int = 0,
    visual_design: dict[str, Any] | None = None,
) -> str:
    from .html_composer import _badge_pill, _promo_palette, _visual_design_values, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template, style_is_bright  # noqa: PLC0415

    # 引线坐标绑定原图构图，有引线时不能动 hero；没有引线（AI hero）就裁掉
    # 多余留白把商品放大。
    if not callout_parts:
        hero = _tighten_hero(hero)

    palette = _promo_palette(category_id, hero)
    head_font, body_font = font_pair(category_id)
    style = resolve_style_template(style_template, category_id)
    bright = style_is_bright(style)
    page_default = "#ffffff" if style == "white" else ("#f4efe6" if bright else "#08090b")
    row_default = (
        "rgba(255,255,255,.92)"
        if style == "white"
        else ("rgba(255,255,255,.72)" if bright else "rgba(255,255,255,.035)")
    )
    design_palette = {
        **palette,
        "page": page_default, "text": "#1f2328" if bright else "#fff",
        "muted": "rgba(31,35,40,.70)" if bright else "rgba(255,255,255,.72)",
        "accent_light": palette["light"], "card_fill": row_default,
        "card_border": "rgba(31,35,40,.08)" if bright else "rgba(255,255,255,.07)",
        "line": "rgba(31,35,40,.08)" if bright else "rgba(255,255,255,.07)",
        "mark_text": "#ffffff", "pane_bg": "",
    }
    palette, (head_font, body_font), icon_style, _ = _visual_design_values(
        visual_design, palette_defaults=design_palette, fonts=(head_font, body_font)
    )
    accent = palette["accent"]
    accent_dark = palette["dark"]
    accent_light = palette["accent_light"]
    page = palette["page"]
    ink = palette["text"]
    grain = "rgba(31,35,40,.025)" if bright else "rgba(255,255,255,.02)"
    sub_ink = palette["muted"]
    row_bg = palette["card_fill"]
    row_border = palette["card_border"]
    # 台面色采样 hero 边缘主色：contain 留白与图同色，无接缝（模糊回声会因
    # 亮度差在 hero 边缘留下白带）。
    pane_bg = palette["pane_bg"] or _edge_tint(hero, "#ffffff" if style == "white" else ("#f3eee5" if bright else "#101216"))
    pane_shadow = (
        "0 26px 60px rgba(60,48,32,.16)" if bright else "0 26px 60px rgba(0,0,0,.5)"
    )
    brand_ink = "rgba(31,35,40,.45)" if bright else "rgba(255,255,255,.55)"
    rows = _details_html(details) or _text_detail_rows(copy)
    # 内容模块：同一模板按商品种子换内容（圆镜/规格/场景）；套装清单保持原结构。
    module_html = ""
    if kind != "set_lineup":
        module_html, _module_name = _details_module_html(details, copy, variant_seed)
    # 6 件以上用紧凑行：行高缩一圈，8 件清单也能装进左栏不溢出画布。
    dlist_class = "dlist is-compact" if len(details) > 5 else "dlist"
    badge_html = _badge_pill(
        badge,
        body_font,
        f"linear-gradient(90deg,{accent_light},{accent})",
        "0 12px 28px rgba(60,48,32,.30)",
    )
    marker_svg = _callout_svg(
        callout_parts,
        size=size,
        accent=accent,
        accent_light=accent_light,
        mark_text=palette["mark_text"],
        line=palette["line"],
        icon_style=icon_style,
    )
    headline = _escape(getattr(copy, "headline", ""))
    subline = _escape(getattr(copy, "subline", ""))
    title_html = (
        '<div class="dtitle">IN THE <span>BOX</span></div>'
        if kind == "set_lineup"
        else '<div class="dtitle">PRODUCT <span>DETAILS</span></div>'
    )
    head_html = (
        f'{title_html}'
        f'<p class="dsub" data-max-height="{size * 0.075:.0f}" '
        f'data-min-height="{size * 0.013:.0f}">{subline}</p>'
        if subline
        else title_html
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{size}px;height:{size}px;overflow:hidden;background:{page}}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden;
  font-family:{head_font};color:{ink};--acc:{accent};--acc2:{accent_dark};--acc-light:{accent_light};
  --card-fill:{row_bg};--card-border:{row_border};--line:{palette['line']};--mark-text:{palette['mark_text']}}}
.grain{{position:absolute;inset:0;pointer-events:none;z-index:2;background:
  repeating-linear-gradient(115deg,{grain} 0 2px,transparent 2px 32px)}}
.left{{position:absolute;left:4%;top:5%;width:30%;height:89%;
  display:flex;flex-direction:column}}
.dtitle{{font-size:{size * 0.045}px;line-height:.94;font-style:italic;text-transform:uppercase;
  letter-spacing:-1px}}
.dtitle span{{color:var(--acc)}}
.dsub{{margin-top:{size * 0.012}px;font-family:{body_font};font-size:{size * 0.0155}px;
  line-height:1.4;color:{sub_ink}}}
.dlist{{margin-top:{size * 0.026}px;flex:1;display:flex;flex-direction:column;
  justify-content:space-evenly;gap:{size * 0.016}px}}
.dlist.is-compact{{margin-top:{size * 0.016}px;gap:{size * 0.008}px}}
.dlist.is-compact .drow{{padding:{size * 0.008}px {size * 0.010}px;gap:{size * 0.009}px}}
.dlist.is-compact .dthumb{{width:{size * 0.075}px;height:{size * 0.075}px;flex-basis:{size * 0.075}px}}
.dlist.is-compact .dcopy b{{font-size:{size * 0.0135}px}}
.dlist.is-compact .dnum{{width:{size * 0.022}px;height:{size * 0.022}px;font-size:{size * 0.0135}px}}
.drow{{position:relative;display:flex;align-items:center;gap:{size * 0.012}px;
  padding:{size * 0.012}px {size * 0.012}px;border-radius:{size * 0.008}px;
  background:{row_bg};border:1px solid {row_border}}}
.dthumb{{width:{size * 0.108}px;height:{size * 0.108}px;flex:0 0 {size * 0.108}px;
  border-radius:{size * 0.007}px;overflow:hidden;border:1px solid var(--acc)}}
.dthumb img{{width:100%;height:100%;object-fit:cover;display:block}}
.dcopy b{{font-size:{size * 0.0155}px;line-height:1.12;text-transform:uppercase;
  letter-spacing:.2px}}
.dnum{{position:absolute;right:{size * 0.009}px;bottom:{size * 0.007}px;
  width:{size * 0.026}px;height:{size * 0.026}px;border-radius:50%;background:var(--acc);
  display:flex;align-items:center;justify-content:center;font-size:{size * 0.016}px;
  font-family:{body_font};font-weight:800;color:#fff}}
/* 没有真实细节图时的文本清单：左侧序号 + 短词，仍是细节版式自己的样子。 */
.drow.is-text{{gap:{size * 0.018}px;padding:{size * 0.014}px {size * 0.016}px;
  border-left:{size * 0.004:.0f}px solid var(--acc)}}
.drow.is-text .didx{{font-family:{body_font};font-size:{size * 0.019}px;font-weight:800;
  letter-spacing:1px;color:var(--acc);min-width:{size * 0.042}px}}
.drow.is-text .dcopy b{{font-size:{size * 0.017}px}}
.pane{{position:absolute;left:36.5%;top:8%;width:59.5%;height:84%;border-radius:{size * 0.014}px;
  overflow:hidden;border:2px solid var(--acc);
  background:radial-gradient(circle at 50% 36%,rgba(255,255,255,.42),rgba(255,255,255,0) 64%),{pane_bg};
  box-shadow:{pane_shadow}}}
.pane .hero{{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}}
/* 真实细节卡：按通过的数量自适应，不把唯一一张拉成半屏圆镜。 */
.detail-proofs{{position:absolute;left:3.5%;bottom:5%;z-index:3;display:flex;gap:{size * 0.010:.0f}px;
  max-width:92%;align-items:flex-end}}
.detail-proof{{width:{size * 0.19:.0f}px;min-width:0;background:rgba(255,255,255,.94);
  border:{size * 0.002:.0f}px solid rgba(28,30,34,.14);border-radius:{size * 0.012:.0f}px;
  padding:{size * 0.006:.0f}px;box-shadow:0 {size * 0.006:.0f}px {size * 0.018:.0f}px rgba(0,0,0,.20)}}
.detail-proof img{{width:100%;height:{size * 0.12:.0f}px;object-fit:cover;display:block;border-radius:{size * 0.008:.0f}px}}
.detail-proof span{{display:block;margin-top:{size * 0.004:.0f}px;text-align:center;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis;font-family:{body_font};font-size:{size * 0.010:.0f}px;
  font-weight:800;letter-spacing:.5px;text-transform:uppercase;color:{ink}}}
.detail-proofs.count-1 .detail-proof{{width:{size * 0.25:.0f}px}}
.detail-proofs.count-1 .detail-proof img{{height:{size * 0.16:.0f}px}}
.pspecs{{position:absolute;left:3.5%;top:3.5%;display:flex;flex-direction:column;
  gap:{size * 0.008:.0f}px;z-index:3;max-width:60%}}
.pchip{{font-family:{body_font};font-size:{size * 0.0115:.0f}px;font-weight:800;
  letter-spacing:.8px;text-transform:uppercase;color:#1c1e22;
  padding:{size * 0.005:.0f}px {size * 0.012:.0f}px;border-radius:99px;
  background:rgba(255,255,255,.86);box-shadow:0 {size * 0.004:.0f}px {size * 0.012:.0f}px rgba(0,0,0,.18)}}
.puse{{position:absolute;left:4%;right:4%;bottom:3%;display:flex;align-items:center;
  justify-content:center;gap:{size * 0.010:.0f}px;z-index:3;
  padding:{size * 0.008:.0f}px {size * 0.012:.0f}px;border-radius:99px;
  background:rgba(255,255,255,.82);
  font-family:{body_font};font-size:{size * 0.0115:.0f}px;font-weight:800;
  letter-spacing:.8px;text-transform:uppercase;color:#1c1e22}}
.puse i{{width:{size * 0.004:.0f}px;height:{size * 0.004:.0f}px;border-radius:50%;
  background:var(--acc);flex:0 0 auto}}
.brand{{position:absolute;left:4%;bottom:3%;font-family:{body_font};font-size:{size * 0.014}px;
  letter-spacing:3px;color:{brand_ink};text-transform:uppercase}}
</style></head><body><div class="stage">
<div class="grain"></div>
{badge_html}
<div class="left">
  {head_html}
  <div class="{dlist_class}">{rows}</div>
</div>
<div class="pane">
  <img class="hero" src="{_data_url(hero)}" alt="">
  {module_html}
</div>
{marker_svg}
<div class="brand">{headline}</div>
</div></body></html>"""


def build_infographic_html(
    kind: str,
    *,
    hero: bytes,
    copy: Any,
    details: Sequence[tuple[bytes, str]] = (),
    callout_parts: Sequence[dict] = (),
    category_id: str = "",
    size: int = 1600,
    style_template: str = "auto",
    badge: str = "",
    variant_seed: int = 0,
    contain: bool = False,
    visual_design: dict[str, Any] | None = None,
) -> str:
    """拼出信息图 HTML（纯字符串，不启动浏览器，便于单测）。"""

    key = str(kind or "").strip()
    if key == "infographic_hero":
        return _hero_document(
            hero=hero,
            copy=copy,
            details=details,
            category_id=category_id,
            size=int(size),
            style_template=style_template,
            variant_seed=variant_seed,
            visual_design=visual_design,
        )
    if key == "infographic_details":
        # 历史 key（2026-12-02 起）：渲染为「使用场景图」——与「卖点场景」同族
        # 的细节清单版式重复且更弱，用户确认换掉。
        return _scene_document(
            hero=hero,
            copy=copy,
            category_id=category_id,
            size=int(size),
            style_template=style_template,
            contain=contain,
            visual_design=visual_design,
        )
    if key == "set_lineup":
        return _details_document(
            hero=hero,
            copy=copy,
            details=details,
            callout_parts=callout_parts,
            category_id=category_id,
            size=int(size),
            style_template=style_template,
            kind=key,
            badge=badge,
            variant_seed=variant_seed,
            visual_design=visual_design,
        )
    raise ValueError(f"未知信息图版式: {kind}")


def _set_family_html(
    *,
    hero: bytes,
    copy: Any,
    category_id: str,
    size: int,
    style_template: str = "auto",
    badge: str = "",
) -> str:
    """全家福海报（对标 Premium Full Image + 真实 listing 白/浅底结构）。

    信息克制（官方指南：图讲故事、字要少）：1 个大标题 + ≤4 个短词 + 1 个角标，
    无正文、无副标题。米白底 + 衬线斜体标题 + 品类强调色 = 与信息图同款语言。
    """
    from .html_composer import _badge_pill, _promo_palette, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template, style_is_bright  # noqa: PLC0415

    palette = _promo_palette(category_id, hero)
    accent = palette["accent"]
    accent_light = palette["light"]
    head_font, body_font = font_pair(category_id)
    style = resolve_style_template(style_template, category_id)
    bright = style_is_bright(style)
    page = "#ffffff" if style == "white" else ("#f4efe6" if bright else "#0c0e12")
    ink = "#1c1e22" if bright else "#f6f3ee"
    sub_ink = "rgba(31,35,40,.60)" if bright else "rgba(246,243,238,.62)"
    kicker_ink = accent if bright else accent_light
    headline = _escape(str(getattr(copy, "headline", "") or "").replace("\n", "<br>"))
    words = [
        _escape(str(item).strip())
        for item in (getattr(copy, "bullets", None) or [])
        if str(item or "").strip()
    ][:4]
    chips = "".join(f'<div class="chip">{word}</div>' for word in words)
    badge_html = _badge_pill(
        badge,
        body_font,
        f"linear-gradient(90deg,{accent_light},{accent})",
        "0 12px 28px rgba(60,48,32,.30)",
    )
    kicker = "COMPLETE SET"
    # 商品放大：显示前裁掉 hero 的多余留白（用户点名「商品太小」）。
    hero = _tighten_hero(hero)
    # 商品台：台面色采样 hero 边缘主色，contain 留白与图同色——白底 hero
    # 不再露出硬白块，也不需要模糊回声（亮度差会留接缝）。
    stage_bg = _edge_tint(hero, "#f6f2ea" if bright else "#171a20")
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{size}px;height:{size}px;overflow:hidden;background:{page}}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden;
  font-family:{head_font};color:{ink}}}
.kicker{{position:absolute;left:5%;top:4%;display:flex;align-items:center;
  gap:{size * 0.010:.0f}px;font-family:{body_font};font-size:{size * 0.0155:.0f}px;
  letter-spacing:{size * 0.005:.0f}px;font-weight:800;color:{kicker_ink};
  text-transform:uppercase}}
.kicker::before{{content:"";width:{size * 0.016:.0f}px;height:{size * 0.016:.0f}px;
  border-radius:{size * 0.003:.0f}px;background:{accent}}}
.dtitle{{position:absolute;left:5%;top:8.6%;width:78%;
  font-size:{size * 0.052:.0f}px;line-height:.98;font-style:italic;
  letter-spacing:-1px;text-transform:uppercase}}
.dtitle span{{color:{accent}}}
.t-rule{{position:absolute;left:5%;top:calc(8.6% + {size * 0.115:.0f}px);
  width:{size * 0.075:.0f}px;height:{size * 0.006:.0f}px;border-radius:99px;
  background:linear-gradient(90deg,{accent_light},{accent})}}
.hero-card{{position:absolute;left:6%;right:6%;top:22%;bottom:14.5%;
  border-radius:{size * 0.022:.0f}px;overflow:hidden;background:{stage_bg};
  border:1px solid rgba(31,35,40,.07);
  box-shadow:0 {size * 0.02:.0f}px {size * 0.05:.0f}px rgba(60,48,32,.18),
    0 {size * 0.004:.0f}px {size * 0.012:.0f}px rgba(60,48,32,.10)}}
.hero-card .hero{{position:absolute;inset:2%;width:96%;height:96%;object-fit:contain}}
.chips{{position:absolute;left:0;right:0;bottom:4.6%;display:flex;
  justify-content:center;gap:{size * 0.014:.0f}px}}
.chip{{font-family:{body_font};font-size:{size * 0.0145:.0f}px;font-weight:700;
  letter-spacing:1.5px;text-transform:uppercase;color:{sub_ink};
  padding:{size * 0.008:.0f}px {size * 0.018:.0f}px;border-radius:99px;
  border:1.5px solid rgba(31,35,40,.14);background:rgba(255,255,255,.55)}}
</style></head><body><div class="stage">
<div class="kicker">{kicker}</div>
<div class="dtitle">{headline}</div>
<div class="t-rule"></div>
<div class="hero-card">
  <img class="hero" src="{_data_url(hero)}" alt="">
</div>
{badge_html}
{f'<div class="chips">{chips}</div>' if chips else ''}
</div></body></html>"""


def _set_value_html(
    *,
    hero: bytes,
    details: Sequence[tuple[bytes, str]],
    copy: Any,
    category_id: str,
    size: int,
    set_count: int = 0,
    style_template: str = "auto",
) -> str:
    """组合价值对比（对标 Premium Dual Images / 官方 bundle 对比模块）。

    左「东拼西凑」（灰卡+散件+✗清单）vs 右「一单配齐」（白卡+全家福+✓清单）；
    无价格、无正文，短句全部 ≤4 词。
    """
    from .html_composer import _promo_palette, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template, style_is_bright  # noqa: PLC0415

    palette = _promo_palette(category_id, hero)
    accent = palette["accent"]
    accent_light = palette["light"]
    head_font, body_font = font_pair(category_id)
    style = resolve_style_template(style_template, category_id)
    bright = style_is_bright(style)
    page = "#ffffff" if style == "white" else ("#f4efe6" if bright else "#0c0e12")
    ink = "#1c1e22" if bright else "#f6f3ee"
    headline = _escape(str(getattr(copy, "headline", "") or "").replace("\n", "<br>"))
    subline = _escape(str(getattr(copy, "subline", "") or "").strip())
    count = max(2, int(set_count or 0) or 2)
    tagline = subline.upper() or "COMPLETE SET IN ONE ORDER"
    if len(tagline) > 56:
        # 标语带只有一行高：太长会换行溢出被裁，按词截断加省略号。
        tagline = (tagline[:56].rsplit(" ", 1)[0] or tagline[:56]).rstrip(" ,") + "…"
    # 商品放大：右图台面里的全家福裁掉多余留白，商品更大更聚焦。
    hero = _tighten_hero(hero)
    stage_bg = _edge_tint(hero, "#ffffff")
    scatter = "".join(
        f'<img src="{_data_url(content)}" style="width:{size * (0.15 if len(details) <= 3 else 0.115):.0f}px;'
        f'height:{size * (0.15 if len(details) <= 3 else 0.115):.0f}px;object-fit:cover;border-radius:{size * 0.012:.0f}px;'
        f'transform:rotate({(-5 + index * 5)}deg);'
        f'box-shadow:0 {size * 0.006:.0f}px {size * 0.014:.0f}px rgba(60,48,32,.18)">'
        for index, (content, _label) in enumerate(list(details)[:4])
    )
    cross_items = "".join(
        f'<div style="display:flex;align-items:center;gap:{size * 0.012:.0f}px;'
        f'background:rgba(176,106,98,.10);border-radius:99px;'
        f'padding:{size * 0.009:.0f}px {size * 0.018:.0f}px">'
        f'<span style="width:{size * 0.028:.0f}px;height:{size * 0.028:.0f}px;'
        f'border-radius:50%;background:#b06a62;color:#fff;display:flex;'
        f'align-items:center;justify-content:center;font-size:{size * 0.017:.0f}px;flex:0 0 auto">✕</span>'
        f'<b style="font-family:{body_font};font-size:{size * 0.018:.0f}px;'
        f'color:rgba(31,35,40,.68);text-transform:uppercase;letter-spacing:1px">{text}</b></div>'
        for text in ("Separate orders", "Separate shipments", "No guaranteed match")
    )
    check_items = "".join(
        f'<div style="display:flex;align-items:center;gap:{size * 0.012:.0f}px;'
        f'background:rgba(46,140,88,.10);border-radius:99px;'
        f'padding:{size * 0.009:.0f}px {size * 0.018:.0f}px">'
        f'<span style="width:{size * 0.028:.0f}px;height:{size * 0.028:.0f}px;'
        f'border-radius:50%;background:#2e8c58;color:#fff;display:flex;'
        f'align-items:center;justify-content:center;font-size:{size * 0.017:.0f}px;flex:0 0 auto">✓</span>'
        f'<b style="font-family:{body_font};font-size:{size * 0.018:.0f}px;'
        f'color:#1c1e22;text-transform:uppercase;letter-spacing:1px">{text}</b></div>'
        for text in (
            f"All {count} pieces included",
            "Matched to work together",
            "One order, ready to go",
        )
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{size}px;height:{size}px;overflow:hidden;background:{page}}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden;
  font-family:{head_font};color:{ink}}}
.dtitle{{position:absolute;left:5%;top:5%;width:88%;
  font-size:{size * 0.046:.0f}px;line-height:1;font-style:italic;
  letter-spacing:-1px;text-transform:uppercase}}
.dtitle span{{color:{accent}}}
.t-rule{{position:absolute;left:5%;top:calc(5% + {size * 0.10:.0f}px);
  width:{size * 0.075:.0f}px;height:{size * 0.006:.0f}px;border-radius:99px;
  background:linear-gradient(90deg,{accent_light},{accent})}}
.panel{{position:absolute;top:19%;height:68%;border-radius:{size * 0.018:.0f}px;
  overflow:hidden;display:flex;flex-direction:column;
  padding:{size * 0.026:.0f}px;gap:{size * 0.018:.0f}px}}
.panel-head{{font-family:{body_font};font-size:{size * 0.019:.0f}px;font-weight:800;
  letter-spacing:3px;text-transform:uppercase;flex:0 0 auto}}
.scatter-row{{flex:0 0 auto;display:flex;align-items:center;justify-content:center;
  gap:{size * 0.016:.0f}px;height:{size * 0.19:.0f}px}}
.items{{flex:1;display:flex;flex-direction:column;justify-content:center;
  gap:{size * 0.014:.0f}px}}
.stagebox{{flex:1;border-radius:{size * 0.012:.0f}px;overflow:hidden;position:relative;
  background:{stage_bg};min-height:0}}
.stagebox img.hero{{position:absolute;inset:2%;width:96%;height:96%;object-fit:contain}}
.tag{{position:absolute;left:0;right:0;bottom:0;height:{size * 0.068:.0f}px;
  background:linear-gradient(90deg,{accent_light},{accent});color:#fff;
  display:flex;align-items:center;justify-content:center;
  font-family:{body_font};font-size:{size * 0.018:.0f}px;font-weight:800;
  letter-spacing:3px;text-transform:uppercase;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding:0 3%}}
</style></head><body><div class="stage">
<div class="dtitle">{headline}</div>
<div class="t-rule"></div>
<div class="panel" style="left:4.5%;width:43.5%;background:#ece7dd;
  border:2px solid rgba(31,35,40,.10);padding-bottom:{size * 0.085:.0f}px">
  <div class="panel-head" style="color:rgba(31,35,40,.55)">BUY SEPARATELY</div>
  <div class="scatter-row">{scatter}</div>
  <div class="items">{cross_items}</div>
</div>
<div class="panel" style="right:4.5%;width:43.5%;background:#ffffff;
  border:3px solid {accent};padding-bottom:{size * 0.085:.0f}px">
  <div class="panel-head" style="color:{accent}">ONE COMPLETE SET</div>
  <div class="stagebox">
    <img class="hero" src="{_data_url(hero)}" alt="">
  </div>
  <div class="items">{check_items}</div>
</div>
<div class="tag">{tagline}</div>
</div></body></html>"""


def _set_scene_html(
    *,
    hero: bytes,
    copy: Any,
    category_id: str,
    size: int,
    style_template: str = "auto",
) -> str:
    """场景实拍（套装第 1 张）：全幅真实场景照 + 底部渐变 + 大标题。

    对标真实 listing 的 lifestyle 图：图讲故事、字极少（1 标题 + ≤3 短词），
    不再叠角标/清单/编号——那些交给后面几张。
    """
    from .html_composer import _promo_palette, font_pair  # noqa: PLC0415
    from .marketing_gen import resolve_style_template  # noqa: PLC0415

    palette = _promo_palette(category_id, hero)
    accent = palette["accent"]
    accent_light = palette["light"]
    head_font, body_font = font_pair(category_id)
    resolve_style_template(style_template, category_id)
    headline = _escape(str(getattr(copy, "headline", "") or "").replace("\n", "<br>"))
    words = [
        _escape(str(item).strip().upper())
        for item in (getattr(copy, "bullets", None) or [])
        if str(item or "").strip()
    ][:3]
    chips = "  ·  ".join(words)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{size}px;height:{size}px;overflow:hidden;background:#0c0e12}}
.stage{{position:relative;width:{size}px;height:{size}px;overflow:hidden;font-family:{head_font}}}
.hero{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}}
.scrim{{position:absolute;inset:0;background:
  linear-gradient(180deg,rgba(0,0,0,.30) 0%,rgba(0,0,0,0) 26%,rgba(0,0,0,.06) 52%,rgba(0,0,0,.72) 100%)}}
.kicker{{position:absolute;left:5%;top:5%;font-family:{body_font};
  font-size:{size * 0.015:.0f}px;letter-spacing:{size * 0.006:.0f}px;font-weight:700;
  color:{accent_light};text-transform:uppercase;
  text-shadow:0 4px 18px rgba(0,0,0,.45)}}
.title{{position:absolute;left:5%;bottom:13.5%;width:82%;
  font-size:{size * 0.058:.0f}px;line-height:.98;font-style:italic;letter-spacing:-1px;
  text-transform:uppercase;color:#fff;
  text-shadow:0 10px 34px rgba(0,0,0,.55)}}
.title span{{color:{accent_light}}}
.chips{{position:absolute;left:5%;bottom:8.4%;font-family:{body_font};
  font-size:{size * 0.017:.0f}px;letter-spacing:2.5px;color:rgba(255,255,255,.86);
  text-transform:uppercase;text-shadow:0 4px 16px rgba(0,0,0,.5)}}
.rule{{position:absolute;left:5%;bottom:11.9%;width:7%;height:4px;border-radius:99px;
  background:linear-gradient(90deg,{accent_light},{accent})}}
</style></head><body><div class="stage">
<img class="hero" src="{_data_url(hero)}" alt="">
<div class="scrim"></div>
<div class="kicker">IN REAL LIFE</div>
<div class="title">{headline}</div>
<div class="rule"></div>
{f'<div class="chips">{chips}</div>' if chips else ''}
</div></body></html>"""


def render_set_scene(
    *,
    hero: bytes,
    copy: Any,
    category_id: str = "",
    size: int = 1600,
    scale: float = 2.0,
    style_template: str = "auto",
) -> bytes:
    """渲染场景实拍图；浏览器不可用时抛异常，由调用方降级。"""
    from .html_composer import (  # noqa: PLC0415
        _downscale_jpeg,
        html_layout_enabled,
        render_html,
    )

    if not html_layout_enabled():
        raise RuntimeError("html layout disabled")
    if not hero:
        raise ValueError("scene image needs a hero image")
    factor = max(1, int(round(float(scale or 1.0))))
    document = _set_scene_html(
        hero=hero,
        copy=copy,
        category_id=category_id,
        size=int(size),
        style_template=style_template,
    )
    content = render_html(document, width=int(size), height=int(size), scale=factor)
    if factor > 1:
        content = _downscale_jpeg(content, int(size))
    return content


def render_set_family(
    *,
    hero: bytes,
    copy: Any,
    category_id: str = "",
    size: int = 1600,
    scale: float = 2.0,
    style_template: str = "auto",
    badge: str = "",
) -> bytes:
    """渲染全家福海报；浏览器不可用时抛异常，由调用方降级。"""
    from .html_composer import (  # noqa: PLC0415
        _downscale_jpeg,
        html_layout_enabled,
        render_html,
    )

    if not html_layout_enabled():
        raise RuntimeError("html layout disabled")
    if not hero:
        raise ValueError("family poster needs a hero image")
    factor = max(1, int(round(float(scale or 1.0))))
    document = _set_family_html(
        hero=hero,
        copy=copy,
        category_id=category_id,
        size=int(size),
        style_template=style_template,
        badge=badge,
    )
    content = render_html(document, width=int(size), height=int(size), scale=factor)
    if factor > 1:
        content = _downscale_jpeg(content, int(size))
    return content


def render_set_value(
    *,
    hero: bytes,
    details: Sequence[tuple[bytes, str]],
    copy: Any,
    category_id: str = "",
    size: int = 1600,
    scale: float = 2.0,
    set_count: int = 0,
    style_template: str = "auto",
) -> bytes:
    """渲染组合价值对比图；浏览器不可用时抛异常，由调用方降级。"""
    from .html_composer import (  # noqa: PLC0415
        _downscale_jpeg,
        html_layout_enabled,
        render_html,
    )

    if not html_layout_enabled():
        raise RuntimeError("html layout disabled")
    if not hero:
        raise ValueError("value compare needs a hero image")
    factor = max(1, int(round(float(scale or 1.0))))
    document = _set_value_html(
        hero=hero,
        details=details,
        copy=copy,
        category_id=category_id,
        size=int(size),
        set_count=set_count,
        style_template=style_template,
    )
    content = render_html(document, width=int(size), height=int(size), scale=factor)
    if factor > 1:
        content = _downscale_jpeg(content, int(size))
    return content


def render_infographic(
    kind: str,
    *,
    hero: bytes,
    copy: Any,
    details: Sequence[tuple[bytes, str]] = (),
    callout_parts: Sequence[dict] = (),
    category_id: str = "",
    size: int = 1600,
    scale: float = 2.0,
    style_template: str = "auto",
    badge: str = "",
    variant_seed: int = 0,
    contain: bool = False,
    visual_design: dict[str, Any] | None = None,
) -> bytes:
    """渲染信息图；浏览器不可用时抛异常，由调用方降级/跳过。"""

    from .html_composer import (  # noqa: PLC0415
        _downscale_jpeg,
        html_layout_enabled,
        render_html,
    )

    if not html_layout_enabled():
        raise RuntimeError("html layout disabled")
    if not hero:
        raise ValueError("infographic needs a hero image")
    factor = max(1, int(round(float(scale or 1.0))))
    document = build_infographic_html(
        kind,
        hero=hero,
        copy=copy,
        details=details,
        callout_parts=callout_parts,
        category_id=category_id,
        size=int(size),
        style_template=style_template,
        badge=badge,
        variant_seed=variant_seed,
        contain=contain,
        visual_design=visual_design,
    )
    content = render_html(document, width=int(size), height=int(size), scale=factor)
    if factor > 1:
        content = _downscale_jpeg(content, int(size))
    return content
