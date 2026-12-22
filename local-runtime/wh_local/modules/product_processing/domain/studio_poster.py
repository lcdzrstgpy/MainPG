"""单次影棚摄影融合的本地草图与确定性文案合成。"""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import html_composer
from .layout_variants import STUDIO_BACKDROPS
from .premium_composer import CANVAS_SIZE, MarketingCopy, _font, filter_copy


STUDIO_FUSION_PROMPT = """Create one finished full-bleed square commercial studio photograph.
Reference 1 is the authoritative original product. Reference 2 is the exact composition
and backdrop guide: it already places the product on the right side of the studio
backdrop with the left side left empty. Any third reference is the empty studio backdrop
plate only, never a product reference.

Rephotograph the product from Reference 1 inside a seamless professional studio set that
matches Reference 2's placement and Reference 3's backdrop color and tone. Keep the
product on the right side of the frame, same scale and position as Reference 2, and keep
the left 40 percent of the frame completely clean, empty seamless backdrop for later
typography. Center the product vertically: its vertical midpoint must sit at about 50
percent of the frame height, with balanced empty backdrop above and below it, and the
product must stay large and prominent rather than shrinking into a bottom corner. Never
push the product toward the bottom edge or the top edge. The backdrop must extend
seamlessly to every edge: absolutely no white box,
no inset rectangle, no border, no frame, no panel, no collage and no pasted cutout look.
Light the product with a soft key light from the upper left, a gentle rim light, natural
perspective, a realistic contact shadow and subtle floor reflection so it looks
physically photographed in this studio. Match exposure, white balance, contrast, color
cast and sharpness between product and backdrop.

Preserve the exact identity, shape, dimensions, proportions, colors, materials,
component count and every real physical label, logo, engraving, printed mark and
decorative detail from Reference 1. Do not erase, replace, translate, simplify or invent
physical markings, and do not redesign or add or remove any product part. Openings,
holes and gaps in the product must show the studio backdrop through them, with no white
fill or leftover background. Ignore any caption, watermark, border, collage or extra
view that may appear in Reference 1 and use only the single product. No people, no
hands, no props, no extra products, no panels, no captions, no headlines, no typography,
no watermarks and no text of any kind. Return only the finished studio photograph,
full-bleed to all four edges.
"""


DARK_STUDIO_BACKDROPS = frozenset({"charcoal_spotlight", "blue_hour", "green_velvet"})


def _studio_plate_square(backdrop: str, size: int = CANVAS_SIZE) -> Image.Image:
    if backdrop not in STUDIO_BACKDROPS:
        raise ValueError("unknown studio backdrop")
    plate = Path(html_composer.__file__).resolve().parents[3] / "data" / "studio-backdrops" / f"{backdrop}.jpg"
    try:
        with Image.open(plate) as background:
            return ImageOps.fit(background.convert("RGB"), (size, size))
    except OSError:
        return Image.new("RGB", (size, size), "#f4eee3")


def _copy_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in str(text or "").splitlines() or [""]:
        line = ""
        for token in re.findall(r"[\u3400-\u9fff]+|[\w’'-]+|[^\w\s]", paragraph, flags=re.UNICODE):
            candidate = f"{line} {token}".strip()
            if draw.textlength(candidate, font=font) <= width:
                line = candidate
                continue
            if line:
                lines.append(line)
                line = ""
            if draw.textlength(token, font=font) <= width:
                line = token
                continue
            for char in token:
                candidate = line + char
                if line and draw.textlength(candidate, font=font) > width:
                    lines.append(line)
                    line = char
                else:
                    line = candidate
        if line:
            lines.append(line)
    return lines


def _compose_pil(source: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    size = CANVAS_SIZE
    with Image.open(BytesIO(source)) as opened:
        product = ImageOps.exif_transpose(opened).convert("RGBA")
    product = ImageOps.contain(product, (round(size * .57), round(size * .84)), Image.Resampling.LANCZOS)
    x = round(size * .43) + (round(size * .57) - product.width) // 2
    y = (size - product.height) // 2
    try:
        plate = Path(html_composer.__file__).resolve().parents[3] / "data" / "studio-backdrops" / f"{backdrop}.jpg"
        with Image.open(plate) as opened:
            background = ImageOps.fit(opened.convert("RGB"), (size, size))
    except OSError:
        background = Image.new("RGB", (size, size), "#f4eee3")
    canvas = Image.new("RGB", (size, size), "#f4eee3")
    canvas.paste(background.crop((0, 0, x, size)), (0, 0))
    right = x + product.width
    canvas.paste(background.crop((right, 0, size, size)), (right, 0))
    alpha = product.getchannel("A")
    if alpha.getextrema() == (255, 255):
        foreground = product.convert("RGB")
        source_luma = ImageOps.grayscale(foreground)
        target_luma = ImageOps.grayscale(background.crop((x, y, right, y + product.height)))
        source_detail = ImageChops.subtract(source_luma, source_luma.filter(ImageFilter.GaussianBlur(radius=18)))
        target_detail = ImageChops.subtract(target_luma, target_luma.filter(ImageFilter.GaussianBlur(radius=18)))
        delta = ImageChops.subtract(target_detail, source_detail)
        foreground = ImageChops.add(foreground, Image.merge("RGB", (delta, delta, delta)))
        foreground = Image.blend(foreground, background.crop((x, y, right, y + product.height)), 0.045)
        canvas.paste(foreground, (x, y))
    else:
        canvas.paste(product, (x, y), alpha)

    draw = ImageDraw.Draw(canvas)
    dark = backdrop in {"charcoal_spotlight", "blue_hour", "green_velvet"}
    ink = "#fffaf0" if dark else "#242321"
    left = round(size * .065)
    max_width = round(size * .34)
    draw.rectangle((left, round(size * .285), left + round(size * .045), round(size * .289)), fill=ink)
    title = filter_copy(copy.headline)
    title_size = round(size * .071)
    min_size = round(size * .038)
    max_height = round(size * .43)
    while title_size > min_size:
        font = _font(title_size, bold=False)
        lines = _copy_lines(draw, title, font, max_width)
        if len(lines) <= 6 and len(lines) * title_size * 1.08 <= max_height:
            break
        title_size = round(title_size * .92)
    else:
        font = _font(min_size, bold=False)
        lines = _copy_lines(draw, title, font, max_width)[:6]
    line_height = round(title_size * 1.08)
    title_top = round(size * .325)
    for index, line in enumerate(lines):
        draw.text((left, title_top + index * line_height), line, font=font, fill=ink, stroke_width=0)

    subline = filter_copy(copy.subline)
    if subline:
        sub_font = _font(round(size * .021), bold=False)
        sub_width = round(size * .35)
        sub_lines = _copy_lines(draw, subline, sub_font, sub_width)[:3]
        sub_top = title_top + len(lines) * line_height + round(size * .025)
        sub_ink = "#eee9df" if dark else "#514b46"
        for index, line in enumerate(sub_lines):
            draw.text((left, sub_top + index * round(size * .032)), line, font=sub_font, fill=sub_ink)

    output = BytesIO()
    canvas.save(output, format="JPEG", quality=94, subsampling=0)
    return output.getvalue()


def _compose(source: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    if backdrop not in STUDIO_BACKDROPS:
        raise ValueError("unknown studio backdrop")
    clean_copy = MarketingCopy(
        headline=filter_copy(copy.headline), subline=filter_copy(copy.subline),
    )
    if html_composer.html_layout_enabled():
        try:
            rendered = html_composer.render_studio(
                hero=source, headline=clean_copy.headline, subline=clean_copy.subline,
                layout="copy_left", backdrop=backdrop,
            )
            if rendered:
                return rendered
        except Exception:  # noqa: BLE001 - 浏览器不可用时复用像素级本地排版
            pass
    return _compose_pil(source, clean_copy, backdrop)


def _compose_fusion_pil(source: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    """AI 融合整图已铺满画面时，只在左侧留白处叠加文案，不重新贴商品。"""
    size = CANVAS_SIZE
    with Image.open(BytesIO(source)) as opened:
        background = ImageOps.exif_transpose(opened).convert("RGB")
    canvas = ImageOps.fit(background, (size, size), Image.Resampling.LANCZOS).convert("RGBA")
    dark = backdrop in DARK_STUDIO_BACKDROPS
    scrim_rgb = (8, 12, 18) if dark else (252, 248, 241)
    scrim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    scrim_draw = ImageDraw.Draw(scrim)
    span = round(size * .55)
    peak = 150 if dark else 165
    for x in range(span):
        alpha = int(peak * ((1 - x / span) ** 1.55))
        scrim_draw.line((x, 0, x, size), fill=(*scrim_rgb, alpha))
    canvas = Image.alpha_composite(canvas, scrim)
    draw = ImageDraw.Draw(canvas)
    ink = "#fffaf0" if dark else "#242321"
    sub_ink = "#eee9df" if dark else "#514b46"
    left = round(size * .065)
    max_width = round(size * .325)
    title = filter_copy(copy.headline)
    title_size = round(size * .066)
    min_size = round(size * .036)
    max_height = round(size * .46)
    while title_size > min_size:
        font = _font(title_size, bold=False)
        lines = _copy_lines(draw, title, font, max_width)
        if len(lines) <= 5 and len(lines) * title_size * 1.08 <= max_height:
            break
        title_size = round(title_size * .92)
    else:
        font = _font(min_size, bold=False)
        lines = _copy_lines(draw, title, font, max_width)[:5]
    line_height = round(title_size * 1.08)
    subline = filter_copy(copy.subline)
    sub_font = _font(round(size * .0205), bold=False)
    sub_lines = _copy_lines(draw, subline, sub_font, max_width)[:3] if subline else []
    sub_lh = round(size * .031)
    accent_gap = round(size * .034)
    sub_gap = round(size * .022) if sub_lines else 0
    total = accent_gap + len(lines) * line_height + sub_gap + len(sub_lines) * sub_lh
    top = max(round(size * .08), min((size - total) // 2, size - round(size * .08) - total))
    draw.rectangle((left, top, left + round(size * .045), top + max(2, round(size * .0026))), fill=ink)
    title_top = top + accent_gap
    for index, line in enumerate(lines):
        draw.text((left, title_top + index * line_height), line, font=font, fill=ink)
    sub_top = title_top + len(lines) * line_height + sub_gap
    for index, line in enumerate(sub_lines):
        draw.text((left, sub_top + index * sub_lh), line, font=sub_font, fill=sub_ink)
    output = BytesIO()
    canvas.convert("RGB").save(output, format="JPEG", quality=94, subsampling=0)
    return output.getvalue()


def build_studio_draft(original: bytes, backdrop: str) -> bytes:
    """制作「右侧商品 + 左侧留白」的摄影构图参考，不把营销文字交给模型生成。"""
    size = CANVAS_SIZE
    plate = _studio_plate_square(backdrop, size)
    try:
        cutout = html_composer.studio_product_cutout(original)
    except Exception:  # noqa: BLE001 - 抠图不可用时退回原图构图参考
        cutout = None
    with Image.open(BytesIO(cutout or original)) as opened:
        product = ImageOps.exif_transpose(opened).convert("RGBA")
    product = ImageOps.contain(product, (round(size * .50), round(size * .86)), Image.Resampling.LANCZOS)
    margin = round(size * .04)
    x = max(margin, min(round(size * .715) - product.width // 2, size - margin - product.width))
    y = max(margin, min(round(size * .5) - product.height // 2, size - margin - product.height))
    plate.paste(product, (x, y), product)
    prepared = BytesIO()
    plate.save(prepared, format="PNG")
    return prepared.getvalue()


def overlay_studio_copy(raw: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    return _compose(raw, copy, backdrop)


def overlay_studio_fusion(raw: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    """在 AI 融合整图上叠加文案；不再二次抠图贴到别的背景板上。"""
    if backdrop not in STUDIO_BACKDROPS:
        raise ValueError("unknown studio backdrop")
    clean_copy = MarketingCopy(
        headline=filter_copy(copy.headline), subline=filter_copy(copy.subline),
    )
    if html_composer.html_layout_enabled():
        try:
            rendered = html_composer.render_studio(
                hero=raw, headline=clean_copy.headline, subline=clean_copy.subline,
                layout="fusion_copy_left", backdrop=backdrop,
            )
            if rendered:
                return rendered
        except Exception:  # noqa: BLE001 - 浏览器不可用时复用像素级本地排版
            pass
    return _compose_fusion_pil(raw, clean_copy, backdrop)


def studio_fusion_layout_issue(raw: bytes) -> str:
    """校验 AI 融合图是否满足「商品在右、左侧留白」的排版前提。"""
    try:
        bounds = html_composer.studio_subject_bounds(raw)
    except Exception:  # noqa: BLE001 - 蒙版检查异常时该候选不合格
        bounds = None
    if not bounds:
        return "studio fusion product bounds unavailable"
    left, top, right, bottom = bounds
    if left < .42:
        return "studio fusion product intrudes into left copy zone"
    if (left + right) / 2 < .58:
        return "studio fusion product not placed on right"
    if right - left > .62:
        return "studio fusion product too wide"
    vertical_center = (top + bottom) / 2
    if vertical_center < .38 or vertical_center > .62:
        return "studio fusion product not vertically centered"
    if right > .985 or top < .015 or bottom > .992:
        return "studio fusion product margins too tight"
    return ""


def compose_studio_fallback(source: bytes, copy: MarketingCopy, backdrop: str) -> bytes:
    return _compose(source, copy, backdrop)


def studio_failure_is_layout_only(issues: Sequence[str]) -> bool:
    """只有每项均明确为文字排版问题时，才允许复用 AI 商品主体。"""
    if not issues:
        return False
    unsafe = (
        "wrong", "mismatch", "different", "identity", "model error", "redesign",
        "deform", "proportion", "shape", "shorter", "missing", "extra", "color",
        "colour", "material", "inconsistent", "merged", "non-reference", "required use",
        "label", "logo", "engraving", "marking", "physical", "altered", "changed",
        "unavailable", "invalid", "unknown", "product", "subject", "handle", "part",
        "bent", "damag", "reference", "object", "incorrect", "hallucinat", "invent",
        "add", "remov", "distort", "geometry", "tint", "texture", "count", "design",
        "无法", "错误", "不符", "变形", "缺失",
        "多余", "颜色", "材质", "标签", "标记", "商标", "刻字", "比例", "结构",
        "商品", "主体", "手柄", "部件", "断裂", "不一致", "变色",
    )
    for issue in issues:
        text = str(issue).strip().lower()
        # 文字遮挡商品是排版问题，但同句中其余商品断言仍必须拒绝。
        text = re.sub(r"\b(overlaps?|overlapping|covers?|covering)\s+(?:the\s+)?(?:product|subject)\b", r"\1", text)
        text = re.sub(r"(文字|文案|标题)(遮挡|重叠)(商品|主体)", r"\1\2", text)
        if not text or any(term in text for term in unsafe):
            return False
        for clause in re.split(r"[;,|。；，]|\.(?:\s+|$)|\band\b|\bplus\b|同时|并且", text.rstrip(".!。")):
            clause = clause.strip()
            if not clause:
                return False
            if clause in {"layout overflow", "layout overlap", "layout issue", "layout unreadable"}:
                continue
            if not re.search(r"headline|subline|caption|typograph|\btext\b|\bcopy\b|font|标题|文案|文字|字号", clause):
                return False
            if not re.search(
                r"overlap|covers?|covering|overflow|unreadable|illegib|legibility|layout|clipp|cropp|too small|"
                r"遮挡|重叠|溢出|难以辨认|不可读|排版|裁切|太小", clause,
            ):
                return False
    return True
