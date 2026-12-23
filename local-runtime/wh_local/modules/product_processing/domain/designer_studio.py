"""设计师模式（Designer Studio）：底图 → 电商设计图（1:1，全部英文）。

底图（4 张轮播）是「固定资产」，本模块**不重画**商品，只在其上做确定性排版：

    底图 + 文案 + 主体框选 ──► 6 层 Z 序合成 ──► 设计图字节

六层 Z 序（从下到上）：
    L0 背景      ── 底图自身模糊提亮（柔雾浅底），与照片同源、无缝
    L1 环境光    ── 顶部/底部渐变遮罩（保证白字可读）
    L2 产品      ── 从底图抠出的主体（白底色差阈值为主、rembg 兜底、失败降级不抠）
    L3 接触阴影  ── 主体脚下的椭圆柔影，制造「站立」感
    L4 装饰件    ── 纯矢量：圆角卡框、药丸条、引线、角度括号
    L5 文字      ── PIL 渲染（模型绝不写字），自动缩字号、对比度校验

首批三个骨架（与参考图一一对应，几何见各 compose_* 的 docstring）：
    S1 ``poster_headline`` 大字报海报
    S2 ``framed_card``     画框卡片（水墨卡片感）
    S5 ``benefit_strip``   卖点条（上图 + 底部信息带）

所有文案走 ``premium_composer.MarketingCopy`` + ``filter_copy``；
文字、卡片、图标全部确定性绘制，产出 JPEG 字节，失败绝不抛异常拖垮主流程。
"""

from __future__ import annotations

import hashlib
import math
from io import BytesIO
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .premium_composer import (
    CANVAS_SIZE,
    MarketingCopy,
    _LIGHT_CARD_EDGE,
    _LIGHT_CARD_FILL,
    _LIGHT_TEXT,
    _fit_lines,
    _font,
    _icon,
    _with_overlay,
    content_bbox_ratios,
    filter_copy,
)

# ─────────────────────────────────────────────────────────────────────────────
# 骨架注册表（骨架名 → 中文说明）。派编排按此顺序取用，用不到时降级复用。
# ─────────────────────────────────────────────────────────────────────────────
SKELETON_POSTER = "poster_headline"  # S1 大字报
SKELETON_CARD = "framed_card"  # S2 画框卡片
SKELETON_STRIP = "benefit_strip"  # S5 卖点条
SKELETONS = (SKELETON_POSTER, SKELETON_CARD, SKELETON_STRIP)

SKELETON_LABELS = {
    SKELETON_POSTER: "S1 大字报",
    SKELETON_CARD: "S2 画框卡",
    SKELETON_STRIP: "S5 卖点条",
}

# rembg 在 CPU 上单次推理 50-80 秒；只对「小图」兜底，大图直接降级不抠。
_REMBG_MAX_EDGE = 1600
# 人像判据/抠图结果缓存（进程内）：三张骨架常复用同一张底图，只算一次。
_PERSON_CACHE: dict[str, bool] = {}
_SUBJECT_CACHE: dict[str, Image.Image | None] = {}


# ─────────────────────────────────────────────────────────────────────────────
# 工具：缩放 / 蒙版 / 对比度
# ─────────────────────────────────────────────────────────────────────────────
def _open(photo: bytes) -> Image.Image:
    return Image.open(BytesIO(photo)).convert("RGB")


def _square(source: Image.Image) -> Image.Image:
    if source.width == source.height:
        return source
    side = min(source.size)
    sx = (source.width - side) // 2
    sy = (source.height - side) // 2
    return source.crop((sx, sy, sx + side, sy + side))


def _cover(source: Image.Image, width: int, height: int) -> Image.Image:
    scale = max(width / max(1, source.width), height / max(1, source.height))
    resized = source.resize(
        (max(width, int(round(source.width * scale))), max(height, int(round(source.height * scale)))),
        Image.LANCZOS,
    )
    left = (resized.width - width) // 2
    top = (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _luminance(rgb: tuple[int, int, int]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _contrast_ratio(l1: float, l2: float) -> float:
    """WCAG 相对对比度（两值都为 0-255 亮度）。"""
    a = (l1 / 255) ** 2.2
    b = (l2 / 255) ** 2.2
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _readable_text_color(background: tuple[int, int, int]) -> tuple[int, int, int]:
    """根据背景亮度选深字或白字，保证 ≥ 4.5:1 对比度。"""
    bg = _luminance(background)
    return (20, 22, 26) if _contrast_ratio(bg, 20) >= _contrast_ratio(bg, 255) else (255, 255, 255)


# ─────────────────────────────────────────────────────────────────────────────
# 主体框选：白底色差阈值抠图 → rembg 兜底 → 不抠（返回 None 由调用方降级）
# ─────────────────────────────────────────────────────────────────────────────
def _white_bg_alpha(source: Image.Image) -> Image.Image | None:
    """白底色差阈值抠图：四角取白底基准，通道差 > 阈值处保留为不透明。

    纯产品白底图（供应商主图）绝大多数是这种；场景图/彩色底识别失败返回 None。
    返回 L 模式蒙版（255=主体，0=背景）。
    """
    work = source.convert("RGB").resize((256, 256), Image.LANCZOS)
    pixels = work.load()

    # 四角取 3x3 均值作为白底基准（避免单点噪点）。
    corners = ((4, 4), (251, 4), (4, 251), (251, 251))
    base = [0, 0, 0]
    for cx, cy in corners:
        for dx in (-2, 0, 2):
            for dy in (-2, 0, 2):
                r, g, b = pixels[cx + dx, cy + dy]
                base[0] += r
                base[1] += g
                base[2] += b
    base = [v / (len(corners) * 9) for v in base]
    if min(base) < 200:  # 底不是白/浅色，视为场景图
        return None

    threshold = 26
    # 用 ImageChops 逐通道做差再合成，替代 6.5 万次 Python 循环（原为最大本地热点）。
    diff = None
    for channel, ref in zip(work.split(), base):
        delta = ImageChops.difference(channel, Image.new("L", (256, 256), int(round(ref))))
        diff = delta if diff is None else ImageChops.add(diff, delta)
    luts = [min(255, v * 255 // (threshold * 3)) for v in range(256)]
    mask = diff.point(luts)
    if sum(mask.histogram()[255:]) < 256 * 256 * 0.02:  # 主体占比过小，判定失败
        return None
    # 边缘羽化 1px，避免硬边
    mask = mask.filter(ImageFilter.GaussianBlur(1.0))
    return mask.resize(source.size, Image.LANCZOS)


def _rembg_alpha(source: Image.Image) -> Image.Image | None:
    """rembg 兜底抠图（可选依赖）；不可用返回 None。"""
    try:
        from rembg import remove  # type: ignore  # noqa: PLC0415
    except Exception:
        return None
    try:
        cut = remove(source, post_process_mask=True)
        alpha = cut.getchannel("A")
        if alpha.getbbox() is None:
            return None
        return alpha
    except Exception:
        return None


def _person_boxes(source: Image.Image, *, skin_ratio: float) -> list[tuple[int, int, int, int]]:
    """疑似「人」的区域列表（原图坐标）；判断不了时返回 []（视为无人）。

    两条本地判据（任一命中即视为带人）：
      1. 肤色占比超阈值：整图缩到 160×160 用经典 RGB 肤色判据统计
         （同 service._marketing_crop_skin_ratio 的思路，纯商品一般 < 0.05）；
      2. 发丝主导：头发是唯一能大面积占据画面的「深色丝状」材质，这里用
         「画面上下贯通的细长深色连通域」近似（长宽比 > 2.5 且面积 > 4%）。
         假发/长直发商品恰好命中，这类商品底图里的人像就是主体本身。
    命中时返回整图（不做精修，宁可直接换用不含照片的排版）。
    """
    work = source.convert("RGB").resize((160, 160), Image.LANCZOS)
    pixels = list(work.getdata())
    total = len(pixels) or 1
    skin = 0
    for r, g, b in pixels:
        if (
            r > 95
            and g > 40
            and b > 20
            and max(r, g, b) - min(r, g, b) > 15
            and abs(r - g) > 15
            and r > g
            and r > b
        ):
            skin += 1
    if skin / total >= skin_ratio:
        return [(0, 0, source.width, source.height)]
    # 发丝判据：深色像素 → 连通域 → 细长且占比大
    dark = Image.new("L", (160, 160), 0)
    dp = dark.load()
    idx = 0
    for y in range(160):
        for x in range(160):
            r, g, b = pixels[idx]
            idx += 1
            if max(r, g, b) < 90:
                dp[x, y] = 255
    if dark.histogram()[255] / total < 0.06:
        return []
    try:
        import numpy as np  # noqa: PLC0415

        arr = np.asarray(dark) > 127
        cols = arr.sum(axis=0)
        rows = arr.sum(axis=1)
        tall = cols > arr.shape[0] * 0.45
        span = int(rows.sum() > arr.shape[1] * 0.45)
        if tall.mean() > 0.08 and span:
            return [(0, 0, source.width, source.height)]
    except Exception:  # noqa: BLE001 - 判据失败按无人处理
        return []
    return []


def has_person(source: Image.Image, *, skin_ratio: float = 0.06) -> bool:
    """底图是否疑似含人（假发/模特实拍）。设计图不允许出现人像。"""
    return bool(_person_boxes(source, skin_ratio=skin_ratio))


def _has_person(source: Image.Image, photo: bytes | None = None) -> bool:
    """带指纹缓存的人像判据：三张骨架可能用同一张底图，只算一次。

    指纹用「底图字节摘要」而不是对象 id——``compose_design_set`` 每次都重新
    ``_open`` 出新的 Image。
    """
    key = hashlib.sha1(photo).hexdigest() if photo else None
    if key is not None and key in _PERSON_CACHE:
        return _PERSON_CACHE[key]
    try:
        ok = has_person(source)
    except Exception:  # noqa: BLE001 - 判据失败按无人处理
        ok = False
    if key is not None:
        if len(_PERSON_CACHE) > 512:
            _PERSON_CACHE.clear()
        _PERSON_CACHE[key] = ok
    return ok


def extract_subject(source: Image.Image, *, allow_rembg: bool = True) -> Image.Image | None:
    """抠出主体（RGBA）；两种方法都失败返回 None。

    返回的 RGBA 已按紧包围盒裁切，并在外圈留 2% 透明边（避免贴到画布时切边）。
    ``allow_rembg=False`` 时只走白底色差阈值（毫秒级），不调用 rembg——
    设计师模式主流程用它，避免单张 55-80 秒的模型推理。
    """
    alpha = _white_bg_alpha(source)
    if alpha is None and allow_rembg:
        # rembg 在 CPU 上单次要 50-80 秒（且每个进程只加载一次模型），
        # 只给「小图」兜底——场景图是满幅背景、抠出来也没意义，直接降级不抠。
        if min(source.size) <= _REMBG_MAX_EDGE:
            alpha = _rembg_alpha(source)
    if alpha is None:
        return None
    bbox = alpha.getbbox()
    if not bbox:
        return None
    rgba = source.convert("RGBA")
    rgba.putalpha(alpha)
    crop = rgba.crop(bbox)
    pad = max(4, int(min(crop.size) * 0.02))
    padded = Image.new("RGBA", (crop.width + pad * 2, crop.height + pad * 2), (0, 0, 0, 0))
    padded.paste(crop, (pad, pad), crop)
    return padded


def _extract_subject_cached(
    source: Image.Image, photo: bytes, *, allow_rembg: bool = False
) -> Image.Image | None:
    """抠图带指纹缓存：同一底图只跑一次（rembg 单次可达 55-80 秒）。"""
    key = hashlib.sha1(photo).hexdigest()
    if key in _SUBJECT_CACHE:
        return _SUBJECT_CACHE[key]
    try:
        subject = extract_subject(source, allow_rembg=allow_rembg)
    except Exception:  # noqa: BLE001 - 抠图失败按不抠处理
        subject = None
    if len(_SUBJECT_CACHE) > 64:
        _SUBJECT_CACHE.clear()
    _SUBJECT_CACHE[key] = subject
    return subject


def _subject_anchor(subject: Image.Image) -> tuple[float, float]:
    """主体质心（相对坐标 0-1）：用来把文字安全区放在「轻」的一侧。"""
    alpha = subject.getchannel("A").resize((64, 64), Image.LANCZOS)
    pixels = alpha.load()
    total = 0.0
    cx = cy = 0.0
    for y in range(64):
        for x in range(64):
            a = pixels[x, y]
            if a > 8:
                total += a
                cx += x * a
                cy += y * a
    if total == 0:
        return 0.5, 0.5
    return (cx / total) / 63.0, (cy / total) / 63.0


# ─────────────────────────────────────────────────────────────────────────────
# 卡片（水墨感）：柔边圆角 + 极淡描边 + 内外投影 + 纸纹颗粒
# ─────────────────────────────────────────────────────────────────────────────
def _paper_grain(size: tuple[int, int], strength: int = 6) -> Image.Image:
    """极淡纸纹噪点（L 模式），叠在卡面上模拟水墨纸的「呼吸感」。"""
    width, height = size
    noise = Image.effect_noise((width, height), strength).convert("L")
    noise = noise.filter(ImageFilter.GaussianBlur(0.6))
    return noise


def paint_ink_card(
    base: Image.Image,
    box: tuple[int, int, int, int],
    *,
    fill: tuple[int, int, int] = _LIGHT_CARD_FILL,
    radius: int | None = None,
    shadow: bool = True,
    rotate: float = 0.0,
    grain: int = 6,
) -> Image.Image:
    """在 base 上画一张水墨卡片（柔边圆角白卡 + 柔和投影 + 极淡纸纹）。

    ``box`` 是 (x0,y0,x1,y1)；``radius`` 缺省按短边 6% 取；``rotate`` 为角度
    （逆时针），用来做「斜放的卡片」；``shadow=False`` 时不加投影（做内嵌小卡）。
    返回贴好卡片的 base（新图）。
    """
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if radius is None:
        radius = max(10, int(min(w, h) * 0.06))

    card = Image.new("RGB", (w, h), fill)
    if grain:
        noise = _paper_grain((w, h), grain)
        card = Image.composite(
            Image.new("RGB", (w, h), (250, 248, 244)), card, noise.point(lambda v: max(0, v - 118))
        )

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(0.5))  # 柔边

    canvas = base.convert("RGBA")

    if shadow:
        pad = max(12, int(min(w, h) * 0.05))
        shadow_layer = Image.new("L", (w + pad * 2, h + pad * 2), 0)
        ImageDraw.Draw(shadow_layer).rounded_rectangle(
            [pad, pad, pad + w, pad + h], radius=radius, fill=110
        )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(max(8, pad // 2)))
        tint = Image.new("RGBA", shadow_layer.size, (40, 34, 24, 0))
        tint.putalpha(shadow_layer)
        offset = max(4, pad // 3)
        canvas.alpha_composite(tint, (x0 - pad, y0 - pad + offset))

    card_rgba = card.convert("RGBA")
    # 极淡描边跟卡片本体一起旋转，避免斜卡上出现一条轴对齐的直线。
    ImageDraw.Draw(card_rgba).rounded_rectangle(
        [0, 0, w - 1, h - 1], radius=radius, outline=(*_LIGHT_CARD_EDGE, 130), width=1
    )
    if rotate:
        card_rgba = card_rgba.rotate(rotate, expand=True, resample=Image.BICUBIC)
        mask = mask.rotate(rotate, expand=True, resample=Image.BICUBIC)

    paste_x = x0 - (card_rgba.width - w) // 2
    paste_y = y0 - (card_rgba.height - h) // 2
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(card_rgba, (paste_x, paste_y), mask)
    canvas.alpha_composite(layer)
    return canvas.convert("RGB")


# ─────────────────────────────────────────────────────────────────────────────
# 背景 / 环境光 / 接触阴影
# ─────────────────────────────────────────────────────────────────────────────
def _soft_page(source: Image.Image, canvas: int) -> Image.Image:
    """L0：底图自身高斯模糊 + 大幅提白，柔雾浅色底（与照片无缝）。"""
    page = _square(source).resize((canvas, canvas), Image.LANCZOS)
    page = page.filter(ImageFilter.GaussianBlur(max(8, int(canvas * 0.038))))
    return Image.blend(page, Image.new("RGB", (canvas, canvas), (255, 255, 255)), 0.86)


def _top_scrim(image: Image.Image, *, ratio: float = 0.28, strength: int = 90) -> Image.Image:
    """L1：顶部渐变遮罩（大标题压在照片上时保证白字可读）。"""
    overlay = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(overlay)
    height = int(image.size[1] * ratio)
    for y in range(height):
        alpha = int(strength * (1 - y / max(1, height)) ** 1.4)
        draw.line([(0, y), (image.size[0], y)], fill=alpha)
    black = Image.new("RGB", image.size, (10, 10, 12))
    base = image.copy()
    base.paste(black, (0, 0), overlay)
    return base


def _bottom_scrim(image: Image.Image, *, ratio: float = 0.34, strength: int = 120) -> Image.Image:
    """L1：底部渐变遮罩（大字报无人像时，底部留白压暗收边）。"""
    overlay = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(overlay)
    height = int(image.size[1] * ratio)
    for y in range(height):
        alpha = int(strength * (1 - y / max(1, height - 1)) ** 1.4)
        draw.line([(0, image.size[1] - 1 - y), (image.size[0], image.size[1] - 1 - y)], fill=alpha)
    black = Image.new("RGB", image.size, (10, 10, 12))
    base = image.copy()
    base.paste(black, (0, 0), overlay)
    return base


def _contact_shadow(
    base: Image.Image, center: tuple[int, int], width: int, *, height: int | None = None
) -> Image.Image:
    """L3：主体脚下椭圆柔影。"""
    cx, cy = center
    h = height or max(10, width // 6)
    layer = Image.new("L", base.size, 0)
    ImageDraw.Draw(layer).ellipse(
        [cx - width // 2, cy - h // 2, cx + width // 2, cy + h // 2], fill=120
    )
    layer = layer.filter(ImageFilter.GaussianBlur(max(8, h // 2)))
    tint = Image.new("RGBA", base.size, (30, 26, 20, 0))
    tint.putalpha(layer)
    return Image.alpha_composite(base.convert("RGBA"), tint).convert("RGB")


# ─────────────────────────────────────────────────────────────────────────────
# 文字：标题块 / 药丸条 / 图标短词
# ─────────────────────────────────────────────────────────────────────────────
def draw_title_block(
    image: Image.Image,
    copy: MarketingCopy,
    *,
    top: int,
    max_width_ratio: float = 0.86,
    base_ratio: float = 0.10,
    align: str = "center",
    fill: tuple[int, int, int] | None = None,
    max_lines: int = 3,
    accent: bool = True,
    left_ratio: float = 0.07,
    stroke: int = 0,
) -> tuple[Image.Image, int]:
    """画大标题（+ 橙色强调条）；返回 (image, 标题底部 y)，供后续排版接续。

    ``stroke`` > 0 时给文字加描边（字色侧的极暗/极亮描边），用于大字报标题压在
    照片/主体上时保证可读，不依赖顶部渐变遮罩是否够深。
    """
    width, height = image.size
    draw = ImageDraw.Draw(image)
    if fill is None:
        corner = image.getpixel((int(width * left_ratio) if align != "center" else width // 2, max(2, top - 2)))
        fill = _readable_text_color(corner)
    max_width = int(width * max_width_ratio)
    lines, font = _fit_lines(
        draw,
        copy.headline,
        base_size=int(width * base_ratio),
        bold=True,
        max_width=max_width,
        max_lines=max_lines,
        min_size=int(width * 0.048),
    )
    y = top
    line_h = int(font.size * 1.06) if hasattr(font, "size") else int(height * 0.06)
    ink_bottom = y
    # 描边色：深字描浅边、浅字描深边，保证压在任何底图上都读得清。
    stroke_fill = (255, 255, 255) if _luminance(fill) < 128 else (18, 18, 22)
    for line in lines:
        text_w = draw.textlength(line, font=font)
        x = (width - text_w) // 2 if align == "center" else int(width * left_ratio)
        if stroke > 0:
            draw.text((x, y), line, font=font, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)
        else:
            draw.text((x, y), line, font=font, fill=fill)
        # 用字形实际包围盒算底线，避免强调条压到字母下缘
        bbox = draw.textbbox((x, y), line, font=font)
        ink_bottom = max(ink_bottom, bbox[3])
        y += line_h
    if accent:
        # 强调条落在最后一行字形底线下方留 4% 行高，不压字。
        bar_top = ink_bottom + max(3, int(line_h * 0.04))
        bar_w = int(width * 0.088)
        bar_h = max(4, int(height * 0.007))
        bar_x = (width - bar_w) // 2 if align == "center" else int(width * left_ratio)
        draw.rounded_rectangle([bar_x, bar_top, bar_x + bar_w, bar_top + bar_h], radius=bar_h // 2, fill=(255, 122, 47))
        y = bar_top + bar_h
    return image, y


def draw_pill_strip(
    image: Image.Image,
    labels: Sequence[str],
    *,
    top: int,
    fill: tuple[int, int, int] = _LIGHT_CARD_FILL,
    text_fill: tuple[int, int, int] = _LIGHT_TEXT,
    edge: tuple[int, int, int] = _LIGHT_CARD_EDGE,
    margin_ratio: float = 0.07,
    max_labels: int = 4,
) -> Image.Image:
    """一排药丸标签（卖点条底部信息带）。"""
    items = [filter_copy(item) for item in labels if str(item or "").strip()][:max_labels]
    if not items:
        return image
    width, height = image.size
    gaps = int(width * 0.014)
    total_w = width - int(width * margin_ratio * 2)
    chip_w = int((total_w - gaps * (len(items) - 1)) / len(items))
    chip_h = int(height * 0.062)
    left = int(width * margin_ratio)

    def paint(painter: ImageDraw.ImageDraw) -> None:
        chip_font = _font(int(width * 0.034), bold=True)
        for index, label in enumerate(items):
            x0 = left + index * (chip_w + gaps)
            painter.rounded_rectangle(
                [x0, top, x0 + chip_w, top + chip_h], radius=chip_h // 2, fill=fill, outline=edge, width=1
            )
            painter.text((x0 + chip_w / 2, top + chip_h / 2), label[:20], font=chip_font, fill=text_fill, anchor="mm")

    return _with_overlay(image, paint)


def draw_icon_row(
    image: Image.Image,
    labels: Sequence[str],
    *,
    top: int,
    text_fill: tuple[int, int, int] = _LIGHT_TEXT,
    max_items: int = 3,
) -> Image.Image:
    """一排「图标 + 短词」（白底卖点条）。"""
    items = [filter_copy(item) for item in labels if str(item or "").strip()][:max_items]
    if not items:
        return image
    width, height = image.size
    col_w = width // len(items)
    icon_size = int(height * 0.068)
    label_font = _font(int(width * 0.034), bold=True)

    def paint(painter: ImageDraw.ImageDraw) -> None:
        for index, label in enumerate(items):
            cx = col_w * index + col_w // 2
            _icon(painter, cx - icon_size // 2, top, icon_size, index, label)
            painter.text((cx, top + icon_size + int(height * 0.018)), label[:22], font=label_font, fill=text_fill, anchor="ma")

    return _with_overlay(image, paint)


# ─────────────────────────────────────────────────────────────────────────────
# 骨架 S1：大字报海报（底部压暗 + 顶部大标题 + 副文案）
# ─────────────────────────────────────────────────────────────────────────────
def _neutral_bg(canvas: int, *, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    """无人像底图：竖向渐变纯色底（不使用任何照片像素）。"""
    column = Image.new("RGB", (1, canvas))
    painter = ImageDraw.Draw(column)
    for y in range(canvas):
        t = y / max(1, canvas - 1)
        painter.point(
            (0, y),
            fill=(
                int(round(top[0] + (bottom[0] - top[0]) * t)),
                int(round(top[1] + (bottom[1] - top[1]) * t)),
                int(round(top[2] + (bottom[2] - top[2]) * t)),
            ),
        )
    return column.resize((canvas, canvas), Image.BILINEAR)


def compose_poster_headline(
    photo: bytes,
    copy: MarketingCopy,
    *,
    canvas_size: int = CANVAS_SIZE,
    subject: Image.Image | None = None,
    person: bool = False,
) -> bytes:
    """S1：整张底图铺满，顶部大标题 + 橙色条（副文案留在卡/条骨架用，避免压主体读不清）。

    ``person`` 为真（底图疑似带人）时不铺原图，改铺无人像的暗色渐变底。
    """
    canvas = canvas_size
    if person:
        image = _neutral_bg(canvas, top=(46, 48, 56), bottom=(20, 21, 26))
        image = _top_scrim(image, ratio=0.42, strength=110)
        image = _bottom_scrim(image, ratio=0.34, strength=120)
    else:
        source = _square(_open(photo))
        image = _cover(source, canvas, canvas)
        image = _top_scrim(image, ratio=0.42, strength=150)

    image, _bottom = draw_title_block(
        image, copy, top=int(canvas * 0.05), base_ratio=0.115, align="center",
        max_lines=2, left_ratio=0.07, stroke=max(3, int(canvas * 0.004)),
    )
    return _finalize(image)


# ─────────────────────────────────────────────────────────────────────────────
# 骨架 S2：画框卡片（水墨卡片感：柔雾底 + 斜放白卡 + 主体压在卡上）
# ─────────────────────────────────────────────────────────────────────────────
def compose_framed_card(
    photo: bytes,
    copy: MarketingCopy,
    *,
    canvas_size: int = CANVAS_SIZE,
    subject: Image.Image | None = None,
    person: bool = False,
) -> bytes:
    """S2：顶部标题 + 中下部斜放白卡 + 主体（抠出）压在卡上。

    版式竖向三段（百分比为 1:1 画布）：
        0.03–0.16  标题块（居中，深字压浅底）
        0.18–0.88  白卡（略斜 2°，圆角 4.5%，柔和投影 + 纸纹）
        卡内       抠出的主体（居中偏上）+ 接触阴影；无抠图时整图 cover 进卡内

    ``person`` 为真（底图疑似带人）时卡内不贴任何照片像素，改成一块浅灰占位底，
    保证设计图里绝不出现人像。
    """
    canvas = canvas_size
    source = None if person else _square(_open(photo))
    image = _soft_page(source, canvas) if source is not None else _neutral_bg(
        canvas, top=(250, 249, 246), bottom=(238, 237, 233)
    )

    # 标题区：先画标题，量出底线，卡片从底线下方开始（避免压字）。
    image, title_bottom = draw_title_block(
        image, copy, top=int(canvas * 0.032), base_ratio=0.092, align="center", max_lines=2,
        left_ratio=0.12, fill=(24, 26, 30), accent=True,
    )
    if copy.subline:
        draw = ImageDraw.Draw(image)
        sub_lines, sub_font = _fit_lines(
            draw, filter_copy(copy.subline), base_size=int(canvas * 0.036), bold=False,
            max_width=int(canvas * 0.66), max_lines=2, min_size=int(canvas * 0.030),
        )
        sub_y = title_bottom + int(canvas * 0.008)
        sub_line_h = int(sub_font.size * 1.22) if hasattr(sub_font, "size") else int(canvas * 0.035)
        for line in sub_lines:
            text_w = draw.textlength(line, font=sub_font)
            draw.text(((canvas - text_w) // 2, sub_y), line, font=sub_font, fill=(96, 98, 104))
            sub_y += sub_line_h
        title_bottom = sub_y + int(canvas * 0.006)

    # 卡片：从标题底线下方 3% 起，占满到画布 88% 高度。
    card_top = max(int(canvas * 0.19), title_bottom + int(canvas * 0.03))
    card_bottom = int(canvas * 0.88)
    card_side = card_bottom - card_top
    card_left = (canvas - card_side) // 2
    image = paint_ink_card(
        image, (card_left, card_top, card_left + card_side, card_bottom),
        rotate=2.0, radius=int(card_side * 0.045),
    )

    if subject is not None:
        # 主体等比放进卡片内 80% 夹层（顶部再让 10% 给卡内留白）
        inner_w = int(card_side * 0.80)
        inner_h = int(card_side * 0.72)
        scale = min(inner_w / subject.width, inner_h / subject.height)
        sw, sh = max(1, int(subject.width * scale)), max(1, int(subject.height * scale))
        scaled = subject.resize((sw, sh), Image.LANCZOS)
        sx = card_left + (card_side - sw) // 2
        sy = card_top + int(card_side * 0.12) + (inner_h - sh) // 2
        image = _contact_shadow(
            image, (sx + sw // 2, sy + sh - int(sh * 0.015)), int(sw * 0.72)
        )
        base_rgba = image.convert("RGBA")
        base_rgba.alpha_composite(scaled, (sx, sy))
        image = base_rgba.convert("RGB")
    elif person or source is None:
        # 疑似带人：卡内不放任何照片像素，只留一张浅灰占位块（纯排版）。
        inner = int(card_side * 0.90)
        px = card_left + (card_side - inner) // 2
        py = card_top + (card_side - inner) // 2
        ImageDraw.Draw(image).rounded_rectangle(
            [px, py, px + inner, py + inner],
            radius=int(inner * 0.04), fill=(236, 235, 231), outline=(226, 225, 220), width=2,
        )
    else:
        # 无抠图：整图 cover 满卡片内部（留 10% 卡边），四边不留白底
        # 卡内实际可用边长 = card_side 的 90%，扣掉投影留边一点点。
        inner = int(card_side * 0.90)
        photo_thumb = _cover(source, inner, inner)
        px = card_left + (card_side - inner) // 2
        py = card_top + (card_side - inner) // 2
        thumb_mask = Image.new("L", (inner, inner), 0)
        ImageDraw.Draw(thumb_mask).rounded_rectangle(
            [0, 0, inner - 1, inner - 1], radius=int(inner * 0.04), fill=255
        )
        image.paste(photo_thumb, (px, py), thumb_mask)
    return _finalize(image)


# ─────────────────────────────────────────────────────────────────────────────
# 骨架 S5：卖点条（上图 + 底部信息带 + 药丸标签 + 图标短词）
# ─────────────────────────────────────────────────────────────────────────────
def compose_benefit_strip(
    photo: bytes,
    copy: MarketingCopy,
    *,
    canvas_size: int = CANVAS_SIZE,
    subject: Image.Image | None = None,
    person: bool = False,
) -> bytes:
    """S5：上方照片铺满 + 底部白信息带（标题 + 药丸短词 + 图标短词）。

    ``person`` 为真（底图疑似带人）时照片区换成无人像的浅色渐变底。
    """
    canvas = canvas_size
    band_h = int(canvas * 0.34)
    photo_h = canvas - band_h

    image = Image.new("RGB", (canvas, canvas), _LIGHT_CARD_FILL)
    if person:
        image.paste(_neutral_bg(canvas, top=(250, 248, 244), bottom=(226, 224, 218)).crop(
            (0, 0, canvas, photo_h)), (0, 0))
    else:
        source = _square(_open(photo))
        # 照片区：cover 到 photo_h，主体不被切
        image.paste(_cover(source, canvas, photo_h), (0, 0))

    # 底部信息带白卡（柔边 + 描线）
    image = paint_ink_card(
        image, (0, photo_h - int(canvas * 0.02), canvas, canvas),
        radius=int(canvas * 0.05), shadow=True, grain=4,
    )

    # 白带里的标题（左对齐）+ 药丸标签
    image, bottom = draw_title_block(
        image, copy, top=photo_h + int(canvas * 0.026),
        base_ratio=0.076, align="left", max_lines=1, left_ratio=0.06,
        fill=(24, 26, 30), accent=True,
    )
    labels = list(copy.bullets or [])[:3]
    if labels:
        image = draw_icon_row(
            image, labels, top=bottom + int(canvas * 0.03), text_fill=(40, 42, 48), max_items=3,
        )
    elif copy.subline:
        # 没有短词时补一行副文案，避免白带右侧空着。
        draw = ImageDraw.Draw(image)
        sub_lines, sub_font = _fit_lines(
            draw, filter_copy(copy.subline), base_size=int(canvas * 0.034), bold=False,
            max_width=int(canvas * 0.88), max_lines=2, min_size=int(canvas * 0.028),
        )
        sub_y = bottom + int(canvas * 0.012)
        for line in sub_lines:
            if sub_y > canvas - int(canvas * 0.05):
                break
            draw.text((int(canvas * 0.06), sub_y), line, font=sub_font, fill=(70, 72, 78))
            sub_y += int(sub_font.size * 1.2) if hasattr(sub_font, "size") else int(canvas * 0.04)
    return _finalize(image)


# ─────────────────────────────────────────────────────────────────────────────
# 共用：轻量锐化 + JPEG 编码
# ─────────────────────────────────────────────────────────────────────────────
def _finalize(image: Image.Image) -> bytes:
    image = image.filter(ImageFilter.UnsharpMask(radius=1.2, percent=50, threshold=3))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 派编排：底图角色 → 骨架映射 + 一次合成
# ─────────────────────────────────────────────────────────────────────────────
# 4 张底图角色（普通模式固定 4 张轮播）→ 首选骨架。按此顺序出 3 张设计图（S1/S2/S5）。
# 底图角色沿用现有轮播的四格语义：1 主图 / 2 使用 / 3 细节 / 4 氛围。
DERIVE_PLAN: tuple[tuple[str, str], ...] = (
    (SKELETON_CARD, "main"),       # S2 画框卡：用主图（白底/干净）
    (SKELETON_POSTER, "lifestyle"),  # S1 大字报：用氛围/使用图（有场景层次）
    (SKELETON_STRIP, "detail"),    # S5 卖点条：用细节图
)

# 只有 S2 画框卡会把抠出的主体压到卡上；S1/S5 是满幅排版，不需要抠图。
# 之前对每张骨架都跑 extract_subject，S1/S5 的 rembg 结果被白白丢弃，
# 单张底图 55-80 秒 × 3 次正是「两条任务 10 分钟」的主因。
_SUBJECT_SKELETONS = (SKELETON_CARD,)


def compose_skeleton(
    name: str,
    photo: bytes,
    copy: MarketingCopy,
    *,
    canvas_size: int = CANVAS_SIZE,
    subject: Image.Image | None = None,
    person: bool = False,
) -> bytes:
    """按骨架名合成；失败返回空 bytes（调用方跳过该张）。"""
    funcs = {
        SKELETON_POSTER: compose_poster_headline,
        SKELETON_CARD: compose_framed_card,
        SKELETON_STRIP: compose_benefit_strip,
    }
    func = funcs.get(name)
    if func is None:
        raise ValueError(f"未知骨架：{name}")
    try:
        return func(photo, copy, canvas_size=canvas_size, subject=subject, person=person)
    except Exception:  # noqa: BLE001 - 单张失败不拖垮整批
        return b""


def compose_design_set(
    carousel_photos: Sequence[bytes],
    copies: Sequence[MarketingCopy] | MarketingCopy,
    *,
    canvas_size: int = CANVAS_SIZE,
    max_count: int = 3,
    photo_order: Sequence[int] | None = None,
    people: Sequence[bool] | None = None,
) -> list[bytes]:
    """底图 + 多份文案 → 设计图列表（最多 max_count 张）。

    ``carousel_photos`` 是 N 张底图字节，默认顺序按 DERIVE_PLAN 的 role 索引取
    （main=0 / lifestyle=1 / detail=2 / ambient=3）。
    ``copies`` 支持：
      - 多份序列：与 DERIVE_PLAN 一一对应；
      - 单份 ``MarketingCopy``：同一份文案三张骨架各用一次（无额外 LLM 调用）。
    ``photo_order``：显式指定每张骨架用第几张底图；缺省用 DERIVE_PLAN 的顺序索引。
    ``people``：与 ``carousel_photos`` 同序的显式「是否带人」标志。服务层用视觉
    闸门算好传进来时以它为准（本地肤色判据对亚洲模特漏判、对假人头模误判，不可单独
    当闸门）；不传时才退回本地 ``_has_person`` 启发式。
    每张只抠一次主体（失败降级整图排版）。
    底图带人时，优先换用轮播里的一张「干净图」来排版，避免设计图出现人像；
    全批都带人才退化为纯排版。
    """
    if not carousel_photos:
        return []
    photos = list(carousel_photos)
    copy_list = list(copies) if isinstance(copies, (list, tuple)) else [copies]
    explicit = list(people) if people is not None else None

    # 预扫描：每张底图的(是否带人, 打开的 source)，用于「带人→换干净图」。
    scanned: list[tuple[bool, Image.Image | None]] = []
    for pos, raw in enumerate(photos):
        try:
            src = _square(_open(raw))
        except Exception:
            scanned.append((False, None))
            continue
        if explicit is not None:
            human = bool(explicit[pos]) if pos < len(explicit) else True
        else:
            human = _has_person(src, raw)
        scanned.append((human, src))
    clean_indexes = [i for i, (human, src) in enumerate(scanned) if not human and src is not None]
    used_clean: set[int] = set()

    results: list[bytes] = []
    for index, (skeleton, _role) in enumerate(DERIVE_PLAN[:max_count]):
        order = photo_order if photo_order is not None else range(len(DERIVE_PLAN))
        picks = list(order)
        photo_index = picks[index] if index < len(picks) else index
        pick = photo_index % len(photos)
        copy = copy_list[index] if index < len(copy_list) else copy_list[-1]
        if copy is None or not str(copy.headline or "").strip():
            # 无文案不出图；骨架无法承载空标题。
            continue

        # 底图疑似带人 → 换一张尚未使用的干净图；用完干净图则退化为纯排版。
        person = scanned[pick][0]
        if person:
            alt = next((i for i in clean_indexes if i not in used_clean), None)
            if alt is not None:
                used_clean.add(alt)
                pick = alt
                person = False
        photo = photos[pick]
        source = scanned[pick][1]
        if source is None:
            continue

        subject = None
        if not person and skeleton in _SUBJECT_SKELETONS:
            # 只有需要抠图主体的骨架才付出 rembg 成本（单次 55-80 秒）。
            subject = _extract_subject_cached(source, photo)
        data = compose_skeleton(
            skeleton, photo, copy, canvas_size=canvas_size, subject=subject, person=person
        )
        if data:
            results.append(data)
    return results
