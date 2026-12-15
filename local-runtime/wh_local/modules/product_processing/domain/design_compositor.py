"""拼装师傅（Compositor）：按 DesignPlan 把「底图 + 组件 + 主体 + 文案」确定性拼成设计图。

与 ``designer_studio`` 的区别：
    - ``designer_studio`` 从照片自身派生渐变/模糊背景；
    - 本模块用**资源库的成片底图**（960²，自带棚拍光效）+ 资源库透明组件层 +
      从商品照抠出的主体，按 DesignPlan 的锚点/角色配比拼装 —— 真正的「组装」。

组件 PNG 实测（每类 4 张、960²、语义复用）是**全画布氛围叠加层**（柔光/雾带/
纸纹），不是 UI 边框；正确用法是铺满画布做低透明度氛围，文字卡由 PIL 确定性绘制：
    氛围装饰 → 全画布柔光（压在主体**下面**，商品不发灰）
    场景道具 → 全画布纸纹/雾带（更低透明度）
    卖点标签 → 取其实心圆角卡当「药丸」底，染画风强调色，文字压在里面
    标题框/角标/价格框 → 不直接铺（会变成整屏半透明方块），由矢量卡替代

层序（下→上）：
    L0 底图       资源库 BKG（cover 到画布）
    L1 氛围/纸纹  组件全画布叠加（低透明度）
    L2 主体       商品照抠图（白底色差；失败退「圆角卡片」，绝不出空图）
    L3 接触阴影   主体脚下椭圆柔影
    L4 标题卡     圆角半透明卡（自动取深/浅）+ 标题/副文案
    L5 标签药丸   组件圆角卡切片 + 英文类目标签

三个确定性图位：
    ``compose_overlay``    主图（AI 直出整图 + 立体字标题 + 标签，零抠图）
    ``compose_detail``     细节图（左栏裁切 + 编号 + 文字，右栏整幅纯图）
    ``compose_scene``      使用场景图（AI 场景直出 + 底部英文信息带）
第 2 张「AI 效果直出」不由本模块负责（生图链路直出）。
资源缺失、组件读不出、抠图失败都降级而非抛异常——主流程不能被拼图拖垮。
"""

from __future__ import annotations

import math
from io import BytesIO
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from .design_assets import ROLE_ATMOS, ROLE_PROP, ROLE_TAG
from .design_director import DesignPlan, scene_caption
from .designer_studio import _white_bg_alpha

CANVAS_SIZE = 1600
_OPAQUE = 128  # 组件 alpha ≥ 128 视为「实心区」，取来当药丸底


# ─────────────────────────────────────────────────────────────────────────────
# 基础工具
# ─────────────────────────────────────────────────────────────────────────────
def _cover(source: Image.Image, width: int, height: int) -> Image.Image:
    scale = max(width / max(1, source.width), height / max(1, source.height))
    resized = source.convert("RGB").resize(
        (max(width, int(round(source.width * scale))), max(height, int(round(source.height * scale)))),
        Image.LANCZOS,
    )
    left = (resized.width - width) // 2
    top = (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _fit_contain(
    source: Image.Image,
    width: int,
    height: int,
    *,
    fill: tuple[int, int, int] = (250, 249, 247),
) -> Image.Image:
    """等比缩放到框内并居中，四周补底色——不裁切商品，保证细节图右栏完整。"""
    scale = min(width / max(1, source.width), height / max(1, source.height))
    sized = source.resize(
        (max(1, int(source.width * scale)), max(1, int(source.height * scale))),
        Image.LANCZOS,
    )
    canvas_img = Image.new("RGB", (width, height), fill)
    canvas_img.paste(sized, ((width - sized.width) // 2, (height - sized.height) // 2))
    return canvas_img


def _load_rgb(path: Path | None) -> Image.Image | None:
    if path is None:
        return None
    try:
        return Image.open(path).convert("RGB")
    except (OSError, ValueError):
        return None


def _load_rgba(path: Path | None) -> Image.Image | None:
    if path is None:
        return None
    try:
        return Image.open(path).convert("RGBA")
    except (OSError, ValueError):
        return None


def _font(size: int, path: str) -> ImageFont.ImageFont:
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    for fallback in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(fallback, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # 旧版 Pillow
        return ImageFont.load_default()


def _luminance(rgb: tuple[int, int, int]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _region_brightness(image: Image.Image, box: tuple[int, int, int, int]) -> float:
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return 200.0
    sample = image.convert("RGB").crop((x0, y0, x1, y1)).resize((8, 8))
    return sum(_luminance(pixel) for pixel in sample.getdata()) / 64


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    """按词折行（不截断单词）；单词本身超宽时按字符硬切。"""
    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        if draw.textlength(word, font=font) > max_width:
            if current:
                lines.append(current)
                current = ""
            chunk = ""
            for char in word:
                if draw.textlength(chunk + char, font=font) > max_width and chunk:
                    lines.append(chunk)
                    chunk = char
                else:
                    chunk += char
            current = chunk
            continue
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def _fit(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    path: str,
    base_size: int,
    min_size: int,
    max_width: int,
    max_lines: int,
) -> tuple[list[str], ImageFont.ImageFont]:
    size = base_size
    while size > min_size:
        font = _font(size, path)
        lines = _wrap(draw, text, font, max_width)
        if len(lines) <= max_lines:
            return lines, font
        size = int(size * 0.9)
    font = _font(min_size, path)
    return _wrap(draw, text, font, max_width)[:max_lines], font


# ─────────────────────────────────────────────────────────────────────────────
# 氛围层
# ─────────────────────────────────────────────────────────────────────────────
def _overlay_full(
    base: Image.Image,
    rgba: Image.Image | None,
    *,
    alpha: float,
    screen: bool = False,
) -> Image.Image:
    """全画布铺一层组件（cover 裁切），低透明度。

    ``screen=True`` 用滤色混合（柔光/雾更适合），否则普通 alpha 叠加（压纸纹）。
    """
    if rgba is None or alpha <= 0:
        return base
    width, height = base.size
    scaled = _cover(rgba.convert("RGB"), width, height).convert("RGBA")
    scaled.putalpha(rgba.getchannel("A").resize((width, height), Image.LANCZOS))
    if alpha < 1.0:
        scaled.putalpha(scaled.getchannel("A").point(lambda v: int(v * alpha)))
    layer = Image.alpha_composite(
        Image.new("RGBA", (width, height), (0, 0, 0, 0)), scaled
    ).convert("RGB")
    result = base.convert("RGB")
    if screen:
        from PIL import ImageChops

        # 滤色：结果 = 1-(1-a)(1-b)，柔光自然的提亮；再按 alpha 与底图混合
        screened = ImageChops.screen(result, layer)
        mask = scaled.getchannel("A")
        result = Image.composite(screened, result, mask)
    else:
        result = Image.composite(layer, result, scaled.getchannel("A"))
    return result


def _pill_texture(rgba: Image.Image | None) -> Image.Image | None:
    """取组件实心区当药丸底（去掉四周透明留白）。"""
    if rgba is None:
        return None
    solid = rgba.getchannel("A").point(lambda v: 255 if v >= _OPAQUE else 0).getbbox()
    if solid is None:
        return None
    if solid[2] - solid[0] < 16 or solid[3] - solid[1] < 8:
        return None
    return rgba.crop(solid)


# ─────────────────────────────────────────────────────────────────────────────
# 调色模板与画面质感（饱和度 / 对比 / 暖调 / 锐化 / 暗角 / 柔光 / 光效 / 颗粒）
# ─────────────────────────────────────────────────────────────────────────────
# 五个可直接复用的调色模板：所有成品图走 ``apply_grade(image, 模板名)`` 即可。
#   saturation 饱和度倍率   contrast 对比度倍率   brightness 亮度倍率
#   warmth     暖调偏移（-20 冷 ~ +20 暖）        sharpen 锐度倍率
#   vignette   暗角强度（0~0.6）                  glow    柔光强度（0~0.5）
#   light_leak 角落光效强度（0~0.4）              grain   颗粒强度（0~0.25）
COLOR_GRADES: dict[str, dict[str, float]] = {
    "clean": {"saturation": 1.00, "contrast": 1.03, "brightness": 1.00, "warmth": 0,
              "sharpen": 1.10, "vignette": 0.10, "glow": 0.08, "light_leak": 0.04, "grain": 0.00},
    "warm": {"saturation": 1.08, "contrast": 1.04, "brightness": 1.01, "warmth": 8,
             "sharpen": 1.12, "vignette": 0.14, "glow": 0.16, "light_leak": 0.12, "grain": 0.03},
    "cinematic": {"saturation": 0.94, "contrast": 1.12, "brightness": 0.97, "warmth": -6,
                  "sharpen": 1.18, "vignette": 0.34, "glow": 0.10, "light_leak": 0.00, "grain": 0.05},
    "vivid": {"saturation": 1.22, "contrast": 1.09, "brightness": 1.02, "warmth": 3,
              "sharpen": 1.24, "vignette": 0.12, "glow": 0.00, "light_leak": 0.06, "grain": 0.00},
    "muted": {"saturation": 0.88, "contrast": 0.98, "brightness": 1.02, "warmth": 4,
              "sharpen": 1.04, "vignette": 0.06, "glow": 0.22, "light_leak": 0.00, "grain": 0.04},
}

# 画风 → 默认调色模板（豆包增强改了画风，调色自动跟着变）
_STYLE_GRADE: dict[str, str] = {
    "简约棚拍": "clean",
    "聚焦高光": "vivid",
    "促销冲击": "vivid",
    "生活质感": "warm",
    "典雅高光": "cinematic",
    "清新活力": "vivid",
    "清新柔光": "muted",
}


def grade_for(plan: DesignPlan) -> str:
    """按画风取默认调色模板名。"""
    return _STYLE_GRADE.get(getattr(plan.visual_style, "key", ""), "clean")


def _warmth(image: Image.Image, amount: float) -> Image.Image:
    shift = int(round(amount))
    if not shift:
        return image
    red, green, blue = image.split()
    red = red.point(lambda v: min(255, max(0, v + shift)))
    blue = blue.point(lambda v: min(255, max(0, v - shift)))
    return Image.merge("RGB", (red, green, blue))


def _vignette(image: Image.Image, strength: float) -> Image.Image:
    """暗角：中心不动，四周按强度压暗。"""
    width, height = image.size
    gradient = Image.radial_gradient("L").resize((width, height), Image.BILINEAR)
    lut = [int(255 - (value / 255.0) * strength * 255) for value in range(256)]
    mask = gradient.point(lut)
    return ImageChops.multiply(image, Image.merge("RGB", (mask, mask, mask)))


def _glow(image: Image.Image, amount: float) -> Image.Image:
    """柔光：整图高斯模糊后滤色，模拟柔焦镜头。"""
    width, height = image.size
    blurred = image.filter(ImageFilter.GaussianBlur(max(2, min(width, height) // 55)))
    return Image.blend(image, ImageChops.screen(image, blurred), amount)


def _light_leak(image: Image.Image, amount: float) -> Image.Image:
    """角落光效：右上角一团暖光，滤色叠加。"""
    width, height = image.size
    leak = Image.new("RGB", (width, height), (0, 0, 0))
    radius = int(min(width, height) * 0.55)
    center = (int(width * 0.88), int(height * 0.08))
    box = (center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius)
    ImageDraw.Draw(leak).ellipse(box, fill=(255, 214, 168))
    leak = leak.filter(ImageFilter.GaussianBlur(radius // 3))
    return Image.blend(image, ImageChops.screen(image, leak), amount)


def _grain(image: Image.Image, amount: float) -> Image.Image:
    """颗粒质感：叠加一层极轻的高斯噪点。"""
    if amount <= 0:
        return image
    noise = Image.effect_noise(image.size, 22).convert("RGB")
    return Image.blend(image, ImageChops.overlay(image, noise), amount)


def apply_grade(image: Image.Image, name: str = "clean") -> Image.Image:
    """按调色模板处理一张成品图（模板名非法时退回 clean）。"""
    spec = COLOR_GRADES.get(name) or COLOR_GRADES["clean"]
    result = image.convert("RGB")
    if spec["brightness"] != 1.0:
        result = ImageEnhance.Brightness(result).enhance(spec["brightness"])
    if spec["saturation"] != 1.0:
        result = ImageEnhance.Color(result).enhance(spec["saturation"])
    if spec["contrast"] != 1.0:
        result = ImageEnhance.Contrast(result).enhance(spec["contrast"])
    result = _warmth(result, spec["warmth"])
    if spec["sharpen"] > 1.0:
        result = result.filter(
            ImageFilter.UnsharpMask(
                radius=max(1, min(result.size) // 500),
                percent=int((spec["sharpen"] - 1.0) * 140),
                threshold=3,
            )
        )
    if spec["glow"]:
        result = _glow(result, spec["glow"])
    if spec["light_leak"]:
        result = _light_leak(result, spec["light_leak"])
    if spec["vignette"]:
        result = _vignette(result, spec["vignette"])
    if spec["grain"]:
        result = _grain(result, spec["grain"])
    return result


def _text_3d(
    image: Image.Image,
    xy: tuple[int, int],
    text: str,
    font,
    fill: tuple[int, int, int],
    *,
    depth: int = 4,
    shadow_alpha: int = 95,
) -> Image.Image:
    """立体字：投影 + 右下厚度 + 顶部亮描边，返回新图（不修改入参）。

    纯 PIL 没有真 3D，用「投影偏移 + 逐层暗色偏移 + 亮描边」三件事凑出体积感，
    在 1600 画布上 depth 取 3-6 就足够。
    """
    x, y = xy
    if not text:
        return image
    # 1) 投影（模糊后压在下层）
    shadow = Image.new("RGBA", image.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text(
        (x + depth, y + int(depth * 1.5)), text, font=font, fill=(0, 0, 0, shadow_alpha)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(1, depth * 1.4)))
    result = Image.alpha_composite(image.convert("RGBA"), shadow).convert("RGB")

    draw = ImageDraw.Draw(result)
    dark = tuple(max(0, int(channel * 0.52)) for channel in fill)
    # 2) 厚度：从最深一层往上叠，全部偏右下
    for step in range(depth, 0, -1):
        draw.text((x + step, y + step), text, font=font, fill=dark)
    # 3) 主字 + 一圈很细的亮描边（描边一粗就变成空心轮廓字，失去体积感）
    light = tuple(min(255, int(channel + (255 - channel) * 0.55)) for channel in fill)
    draw.text(
        (x, y), text, font=font, fill=fill,
        stroke_width=max(1, depth // 4), stroke_fill=light,
    )
    return result


# ─────────────────────────────────────────────────────────────────────────────
# 主体
# ─────────────────────────────────────────────────────────────────────────────
def _extract(photo: bytes) -> Image.Image | None:
    """白底商品照 → 紧裁 RGBA；抠不出返回 None（调用方退卡片）。

    ``_white_bg_alpha`` 用 26 的软阈值，浅色商品（白/浅灰）和白底差异小，会被抠成
    半透明「幽灵」并留一圈白色描边。所以这里补两步确定性收尾：
      1. 低阈值重算一遍「主体区」，再向内缩 2px（去掉白边）；
      2. 主体区内部二值回拉为完全不透明，边缘保留原软蒙版做 1px 过渡。
    主体区占比超出合理范围（没分开 / 整屏）时判定失败，交给卡片兜底。
    """
    try:
        source = Image.open(BytesIO(photo)).convert("RGB")
    except (OSError, ValueError):
        return None

    # 合成一版「干净」商品：白底 → 纯白、近似白色的 AES 噪声/光晕 → 纯白。
    # 白底图的背景常带 2-258 的暗噪声，软阈值抠图会把它们当成主体，留下发丝状
    # 亮边（白耳机尤其明显）。先合成再抠，边缘就是商品自身的轮廓。
    source = _flatten_white(source)
    if max(source.size) > 1400:
        factor = 1400 / max(source.size)
        source = source.resize((int(source.width * factor), int(source.height * factor)), Image.LANCZOS)
    alpha = _white_bg_alpha(source)
    if alpha is None:
        return None

    # 1) 低阈值重算主体区（只看「和底不同」，比软蒙版更宽），再内缩去白边
    solid = _solid_region(source)
    if solid is not None:
        area = sum(solid.histogram()[128:]) / max(1, solid.width * solid.height)
        if 0.02 <= area <= 0.94:
            # 只有「厚实」主体才敢硬回拉：浅色商品（白耳机）内部差异本来就低，
            # 二值回拉会把轮廓打成白圈碎边，这类保留软蒙版 + 松下阈值。
            if _interior_contrast(source) >= _SOLID_INTERIOR_MIN:
                inner = solid.filter(ImageFilter.MinFilter(5))  # 内缩 2px
                alpha = Image.composite(Image.new("L", source.size, 255), alpha, inner)
            else:
                alpha = _soft_white_alpha(source, threshold=10)
        elif area > 0.94:
            return None  # 主体和白底没分开，硬抠会切掉商品，交给卡片兜底

    # 2) 内部空洞回填：白/浅色商品被轮廓围住的部分会抠成透明，整件商品只剩描边。
    #    从画布四边把「透明区」连通出去，剩下的透明块都是被主体围住的内部，回填为不透明。
    alpha = _fill_holes(alpha)

    bbox = alpha.getbbox()
    if not bbox:
        return None
    rgba = source.convert("RGBA")
    rgba.putalpha(alpha.filter(ImageFilter.GaussianBlur(1.0)))
    return rgba.crop(bbox)


# 白底图「近似白」判定：四角基准亮度 ≥ 该值、且通道差低于 _NEAR_WHITE_DIFF 的像素
# 一律归为背景（只作用于与画布四边连通的区域）。阈值与 ``_white_bg_alpha`` 的软阈值
# 26 对齐，否则差 14-26 的背景噪点会被抠成半透明，在商品外圈留下一圈白色光晕。
_NEAR_WHITE_MIN = 235
_NEAR_WHITE_DIFF = 26


def _flatten_white(source: Image.Image) -> Image.Image:
    """把**与画布四边连通**的近似白像素压成纯白；被主体围住的白不动。

    只压背景，不压商品：白耳机/白杯子的本体虽然也接近白色，但它是被轮廓围住的
    封闭区域，不连通画布边缘，因此原样保留。
    """
    work = source.convert("RGB")
    small = work.resize((256, 256), Image.LANCZOS)
    pixels = small.load()
    base = [0.0, 0.0, 0.0]
    for cx, cy in ((4, 4), (251, 4), (4, 251), (251, 251)):
        r, g, b = pixels[cx, cy]
        base[0] += r / 4
        base[1] += g / 4
        base[2] += b / 4
    if min(base) < _NEAR_WHITE_MIN:
        return work

    # 1) 小图上算「近似白」位掩码（265 级差都算背景噪声）
    near = None
    for channel, ref in zip(small.split(), base):
        delta = ImageChops.difference(channel, Image.new("L", (256, 256), int(round(ref))))
        bit = delta.point([255 if v <= _NEAR_WHITE_DIFF else 0 for v in range(256)])
        near = bit if near is None else ImageChops.multiply(near, bit)

    # 2) 只保留与四边连通的块：非白区当墙，从边缘灌水标记背景
    blocked = near.point(lambda v: 0 if v >= 128 else 255)
    marker = blocked.copy()
    for seed in ((0, 0), (255, 0), (0, 255), (255, 255), (128, 0), (128, 255), (0, 128), (255, 128)):
        if marker.getpixel(seed) == 0:
            ImageDraw.floodfill(marker, seed, 128)
    background = marker.point(lambda v: 255 if v == 128 else 0)
    background = background.resize(work.size, Image.LANCZOS).point(lambda v: 255 if v >= 128 else 0)
    if not background.getbbox():
        return work
    return Image.composite(Image.new("RGB", work.size, (255, 255, 255)), work, background)


def _fill_holes(alpha: Image.Image) -> Image.Image:
    """把被主体包围的透明孔洞回填为不透明（白/浅色商品不再只剩描边）。"""
    size = (256, 256)
    small = alpha.point(lambda v: 255 if v >= 128 else 0).resize(size, Image.LANCZOS)
    small = small.point(lambda v: 255 if v >= 128 else 0)
    marker = small.copy()
    # 从四边中点 + 四角灌水标记「通向画布外的透明区」
    for seed in ((0, 0), (255, 0), (0, 255), (255, 255), (128, 0), (128, 255), (0, 128), (255, 128)):
        if marker.getpixel(seed) == 0:
            ImageDraw.floodfill(marker, seed, 128)
    outside = [value == 128 for value in marker.getdata()]
    holes = Image.new("L", size, 0)
    holes.putdata(
        [
            255 if (value == 0 and not is_outside) else 0
            for value, is_outside in zip(small.getdata(), outside)
        ]
    )
    if not holes.getbbox():
        return alpha
    holes = holes.resize(alpha.size, Image.LANCZOS)
    return ImageChops.lighter(alpha, holes)


def _soft_white_alpha(source: Image.Image, *, threshold: int) -> Image.Image | None:
    """浅色商品专用：低阈值软蒙版（原尺寸），不用二值硬切。底非浅色返回 None。"""
    work = source.convert("RGB").resize((256, 256), Image.LANCZOS)
    pixels = work.load()
    base = [0.0, 0.0, 0.0]
    for cx, cy in ((4, 4), (251, 4), (4, 251), (251, 251)):
        r, g, b = pixels[cx, cy]
        base[0] += r / 4
        base[1] += g / 4
        base[2] += b / 4
    if min(base) < 200:
        return None
    from PIL import ImageChops

    diff = None
    for channel, ref in zip(work.split(), base):
        delta = ImageChops.difference(channel, Image.new("L", (256, 256), int(round(ref))))
        diff = delta if diff is None else ImageChops.add(diff, delta)
    luts = [min(255, v * 255 // max(1, threshold * 3)) for v in range(256)]
    mask = diff.point(luts)
    if sum(mask.histogram()[8:]) < 256 * 256 * 0.02:
        return None
    return mask.filter(ImageFilter.GaussianBlur(1.0)).resize(source.size, Image.LANCZOS)


# 浅色主体判定：主体区与白底的平均亮度差低于它，说明商品本身接近白色。
_SOLID_INTERIOR_MIN = 18.0


def _interior_contrast(source: Image.Image) -> float:
    """主体区（非白区）与白底的平均亮度差，用来区分深色/浅色商品。"""
    work = source.convert("RGB").resize((128, 128), Image.LANCZOS)
    region = _solid_region(source)
    if region is None:
        return 0.0
    small = region.resize((128, 128), Image.LANCZOS)
    gray = work.convert("L")
    inside = [p for p, m in zip(gray.getdata(), small.getdata()) if m >= 128]
    if not inside:
        return 0.0
    return 255.0 - sum(inside) / len(inside)


def _solid_region(source: Image.Image) -> Image.Image | None:
    """低阈值（12）的「非白底」二值区（原图尺寸）；底不是浅色返回 None。"""
    work = source.convert("RGB").resize((256, 256), Image.LANCZOS)
    pixels = work.load()
    corners = ((4, 4), (251, 4), (4, 251), (251, 251))
    base = [0.0, 0.0, 0.0]
    for cx, cy in corners:
        r, g, b = pixels[cx, cy]
        base[0] += r / 4
        base[1] += g / 4
        base[2] += b / 4
    if min(base) < 200:
        return None
    diff = None
    from PIL import ImageChops

    for channel, ref in zip(work.split(), base):
        delta = ImageChops.difference(channel, Image.new("L", (256, 256), int(round(ref))))
        diff = delta if diff is None else ImageChops.add(diff, delta)
    threshold = 12
    luts = [255 if v >= threshold else 0 for v in range(256)]
    return diff.point(luts).resize(source.size, Image.LANCZOS)




def _place_subject(
    base: Image.Image,
    subject: Image.Image | None,
    anchor: dict[str, float],
    *,
    top_limit: int = 0,
) -> Image.Image:
    """按锚点把主体放进主图安全区（中心 60% 平整柔光区），并补接触阴影。

    ``top_limit`` 是标题卡下沿：主体太高时先缩再下移，避免高个商品（花瓶/长柄）
    的顶部被标题卡盖住。
    """
    if subject is None:
        return base
    width, height = base.size
    target = int(width * max(0.35, min(0.85, anchor.get("scale", 0.62))))
    factor = min(target / subject.width, target / subject.height)
    scaled = subject.resize(
        (max(1, int(subject.width * factor)), max(1, int(subject.height * factor))), Image.LANCZOS
    )
    cx = int(width * anchor.get("x", 0.5))
    cy = int(height * anchor.get("y", 0.52))
    left = max(0, min(width - scaled.width, cx - scaled.width // 2))
    top = max(0, min(height - scaled.height, cy - scaled.height // 2))
    if top_limit > top:
        limit = min(top_limit, int(height * 0.55))  # 标题卡再高也不吃过大半幅
        floor = int(height * 0.90)  # 商品底沿不出画：太高就再缩，不能靠往下挪
        available = floor - limit
        if available > 0:
            shrink = min(1.0, available / scaled.height)
            if shrink < 1.0:
                scaled = scaled.resize(
                    (max(1, int(scaled.width * shrink)), max(1, int(scaled.height * shrink))),
                    Image.LANCZOS,
                )
                left = max(0, min(width - scaled.width, cx - scaled.width // 2))
        top = max(0, min(height - scaled.height, limit))

    shadow_w = int(scaled.width * 0.82)
    shadow_h = max(12, int(scaled.height * 0.08))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).ellipse(
        [
            left + (scaled.width - shadow_w) // 2,
            top + scaled.height - shadow_h // 2,
            left + (scaled.width + shadow_w) // 2,
            top + scaled.height + shadow_h // 2,
        ],
        fill=110,
    )
    mask = mask.filter(ImageFilter.GaussianBlur(max(8, shadow_h // 2)))
    shade = Image.new("RGBA", (width, height), (28, 24, 18, 0))
    shade.putalpha(mask)
    base = Image.alpha_composite(base.convert("RGBA"), shade)
    base.paste(scaled, (left, top), scaled)
    return base.convert("RGB")


def _photo_card(
    base: Image.Image,
    photo: bytes | None,
    anchor: dict[str, float],
    *,
    top_limit: int = 0,
) -> Image.Image:
    """抠图失败时的保底：圆角卡片居中，保持主体造型不重画。"""
    if not photo:
        return base
    try:
        source = Image.open(BytesIO(photo)).convert("RGB")
    except (OSError, ValueError):
        return base
    width, height = base.size
    # 卡片边长与缩放锚点分开算：锚点 scale 是「主体长边占比」（视觉 bbox 常见 0.4-0.9），
    # 直接当边长会让超大主体撑满画面。卡片上限再受 top_limit 约束，不能钻到标题卡下面。
    side = int(width * max(0.42, min(0.62, anchor.get("scale", 0.62) * 0.72)))
    if top_limit > 0:
        floor = int(height * 0.90)
        side = int(min(side, max(width * 0.4, floor - top_limit - int(height * 0.04))))
    square = _cover(source, side, side)
    radius = int(side * 0.06)
    card_mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle([0, 0, side - 1, side - 1], radius=radius, fill=255)
    cx = int(width * anchor.get("x", 0.5))
    cy = int(height * anchor.get("y", 0.52))
    top = max(0, min(height - side, cy - side // 2))
    if top_limit > top:
        top = max(0, min(height - side, top_limit))
    pos = (max(0, min(width - side, cx - side // 2)), top)
    base.paste(square, pos, card_mask)
    return base


# ─────────────────────────────────────────────────────────────────────────────
# 文字卡
# ─────────────────────────────────────────────────────────────────────────────
def _rounded_card(
    image: Image.Image,
    *,
    box: tuple[int, int, int, int],
    radius: int,
    light: bool,
) -> Image.Image:
    """画一张带柔和投影的圆角半透明卡（深底→深卡白字，浅底→白卡深字）。"""
    width, height = image.size
    x0, y0, x1, y1 = box
    radius = max(6, min(radius, min(x1 - x0, y1 - y0) // 2))

    shadow = Image.new("L", (width, height), 0)
    ImageDraw.Draw(shadow).rounded_rectangle(
        [x0 + 4, y0 + 10, x1 + 4, y1 + 10], radius=radius, fill=70
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(6, radius // 2)))
    shade = Image.new("RGBA", (width, height), (16, 14, 12, 0))
    shade.putalpha(shadow)
    image = Image.alpha_composite(image.convert("RGBA"), shade)

    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if light:
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=(252, 252, 252, 232))
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=(255, 255, 255, 255), width=2)
    else:
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=(18, 20, 24, 222))
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=(255, 255, 255, 60), width=2)
    return Image.alpha_composite(image, layer).convert("RGB")


def _text_plan(
    draw: ImageDraw.ImageDraw,
    plan: DesignPlan,
    canvas: int,
) -> tuple[list[str], ImageFont.ImageFont, list[str], ImageFont.ImageFont | None, int, int]:
    """算标题/副文案的折行、字号与文字块尺寸（先算后画卡，保证卡贴着字）。"""
    headline = str(plan.copy.get("headline", "")).strip()
    subline = str(plan.copy.get("subline", "")).strip()
    max_width = int(canvas * 0.78)
    sub_lines: list[str] = []
    sub_font = None
    sub_h = 0
    if subline:
        sub_size = int(canvas * 0.028)
        sub_lines, sub_font = _fit(
            draw, subline, path=plan.fonts.get("subtitle", ""),
            base_size=sub_size, min_size=max(12, int(sub_size * 0.7)),
            max_width=max_width, max_lines=1,
        )
        sub_h = int(getattr(sub_font, "size", sub_size) * 1.35)
    lines, font = _fit(
        draw, headline, path=plan.fonts.get("title", ""),
        base_size=int(canvas * 0.072), min_size=int(canvas * 0.034),
        max_width=max_width, max_lines=2,
    )
    line_h = int(getattr(font, "size", 40) * 1.08)
    text_h = line_h * len(lines) + (sub_h + int(canvas * 0.008) if sub_lines else 0)
    longest = max(
        [draw.textlength(line, font=font) for line in lines]
        + [draw.textlength(line, font=sub_font) for line in sub_lines]
        if sub_font
        else [draw.textlength(line, font=font) for line in lines]
    )
    return lines, font, sub_lines, sub_font, int(longest), text_h


def _title_box(plan: DesignPlan, canvas: int) -> tuple[int, int, int, int] | None:
    """标题卡外框（先算后画；也给主体摆位当上边界用）。"""
    probe = Image.new("RGB", (canvas, canvas), (255, 255, 255))
    draw = ImageDraw.Draw(probe)
    lines, _font_, _sub_lines, _sub_font, text_w, text_h = _text_plan(draw, plan, canvas)
    if not lines or not lines[0]:
        return None
    pad_x, pad_y = int(canvas * 0.042), int(canvas * 0.026)
    card_w = min(int(canvas * 0.92), text_w + pad_x * 2)
    card_h = text_h + pad_y * 2
    x0 = (canvas - card_w) // 2
    y0 = int(canvas * 0.038)
    return (x0, y0, x0 + card_w, y0 + card_h)


def _draw_title(image: Image.Image, plan: DesignPlan, canvas: int) -> Image.Image:
    draw = ImageDraw.Draw(image)
    lines, font, sub_lines, sub_font, text_w, text_h = _text_plan(draw, plan, canvas)
    if not lines or not lines[0]:
        return image
    box = _title_box(plan, canvas)
    if box is None:
        return image
    x0, y0, _x1, _y1 = box
    pad_x, pad_y = int(canvas * 0.042), int(canvas * 0.026)
    card_w = min(int(canvas * 0.92), text_w + pad_x * 2)
    light = _region_brightness(image, box) > 128
    image = _rounded_card(image, box=box, radius=int(canvas * 0.022), light=light)

    draw = ImageDraw.Draw(image)
    fill = (26, 28, 33) if light else (255, 255, 255)
    line_h = int(getattr(font, "size", 40) * 1.08)
    y = y0 + pad_y
    for line in lines:
        width = draw.textlength(line, font=font)
        draw.text((x0 + (card_w - width) / 2, y), line, font=font, fill=fill)
        y += line_h
    if sub_lines and sub_font is not None:
        y += int(canvas * 0.008)
        sub_fill = (74, 78, 84) if light else (222, 224, 228)
        for line in sub_lines:
            width = draw.textlength(line, font=sub_font)
            draw.text((x0 + (card_w - width) / 2, y), line, font=sub_font, fill=sub_fill)
    return image


def _draw_tag(
    image: Image.Image,
    plan: DesignPlan,
    canvas: int,
    texture: Image.Image | None,
    *,
    corner: str = "bottom",
) -> Image.Image:
    """英文类目标签：默认左下，标题占底部时改到左上，避免两块挤在一起。"""
    text = str(plan.copy.get("tag", "")).strip().upper()
    if not text:
        return image
    probe = ImageDraw.Draw(image)
    font = _font(max(16, int(canvas * 0.028)), plan.fonts.get("cta", ""))
    text_w = probe.textlength(text, font=font)
    pill_w = int(text_w + canvas * 0.056)
    pill_h = int(canvas * 0.062)
    x0 = int(canvas * 0.055)
    if corner == "bottom":
        y1 = int(canvas * 0.955)
        y0 = y1 - pill_h
    else:
        y0 = int(canvas * 0.045)
        y1 = y0 + pill_h
    box = (x0, y0, x0 + pill_w, y1)

    if texture is not None:
        pill = _cover(texture, pill_w, pill_h).convert("RGBA")
        mask = Image.new("L", (pill_w, pill_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, pill_w - 1, pill_h - 1], radius=pill_h // 2, fill=255)
        pill.putalpha(mask)
        image.paste(pill, (x0, y0), pill)
    else:
        layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
        ImageDraw.Draw(layer).rounded_rectangle(
            [x0, y0, x0 + pill_w, y1], radius=pill_h // 2, fill=(*plan.visual_style.accent, 235)
        )
        image = Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")

    draw = ImageDraw.Draw(image)
    bright = _region_brightness(image, box) > 140
    fill = (24, 26, 30) if bright else (255, 255, 255)
    draw.text(
        (x0 + (pill_w - text_w) / 2, y0 + (pill_h - getattr(font, "size", 18) * 1.22) / 2),
        text, font=font, fill=fill,
    )
    return image


# ─────────────────────────────────────────────────────────────────────────────
# 主图
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# 路线 A：AI 直出整图 + 本地叠层（不抠图、不拼主体）
# ─────────────────────────────────────────────────────────────────────────────
def _edge_grid(image: Image.Image, size: int = 96) -> list[int]:
    """缩到 96² 求边缘强度，作为「哪里有商品、哪里是空背景」的判据。"""
    gray = image.convert("L").resize((size, size), Image.LANCZOS)
    return list(gray.filter(ImageFilter.FIND_EDGES).getdata())


def _bg_color(image: Image.Image, size: int = 96) -> tuple[int, int, int]:
    """四边像素通道中位数 = 场景背景色（用来区分「空背景」与「商品表面」）。"""
    pixels = list(image.convert("RGB").resize((size, size), Image.LANCZOS).getdata())
    border = []
    for i in range(size):
        border.append(pixels[i])
        border.append(pixels[(size - 1) * size + i])
        border.append(pixels[i * size])
        border.append(pixels[i * size + size - 1])

    def median(channel: int) -> int:
        values = sorted(pixel[channel] for pixel in border)
        return values[len(values) // 2]

    return (median(0), median(1), median(2))


def _text_subject_mask(
    image: Image.Image, canvas: int, grid: list[int] | None = None, size: int = 96
) -> tuple[list[bool], tuple[int, int, int, int] | None]:
    """用显著性（色差 + 边缘）的连通团标出商品主体，返回 (96² 掩码, 主体外框)。

    为什么不用行/列投影：背景墙纹、道具、投影都会被算进主体，把框撑满整张画布，
    标题就无处可放。这里按「能量大的连通团」取主体像素掩码，判定文字块是否压商品
    时用掩码覆盖率而不是外框相交——外框可能横跨整幅画面（如四周有装饰边框）。
    """
    grid = grid if grid is not None else _edge_grid(image, size)
    pixels = list(image.convert("RGB").resize((size, size), Image.LANCZOS).getdata())
    bg = _bg_color(image, size)
    scores = [0.0] * (size * size)
    active: list[bool] = [False] * (size * size)
    for y in range(size):
        base = y * size
        for x in range(size):
            pixel = pixels[base + x]
            diff = (
                abs(pixel[0] - bg[0]) + abs(pixel[1] - bg[1]) + abs(pixel[2] - bg[2])
            ) / 3.0
            score = diff * 0.85 + grid[base + x] * 0.55
            scores[base + x] = score
            active[base + x] = score >= 34
    # 阈值自适应：整体越杂（背景纹理多），门槛越高，避免背景碎片连成一片。
    values = sorted(score for score in scores if score >= 34)
    if len(values) >= 24:
        threshold = max(34.0, values[int(len(values) * 0.55)])
        active = [score >= threshold for score in scores]
    # 先膨胀 1 格再取连通团：商品的高光/暗部之间可能被低对比隔断，
    # 不膨胀会把商品拆成几个团，只框住最亮的一块。
    grown = list(active)
    for y in range(size):
        for x in range(size):
            if active[y * size + x]:
                continue
            for ny in range(max(0, y - 1), min(size, y + 2)):
                row = ny * size
                if active[row + x] or (x > 0 and active[row + x - 1]) or (
                    x + 1 < size and active[row + x + 1]
                ):
                    grown[y * size + x] = True
                    break
    active = grown

    # 连通团（4 邻域），权重 = 团内 score 之和；保留权重达最大团 10% 的团，
    # 商品主体常被拆成「本体 + 阴影/高光」几块，只留最大块会漏掉其余部分。
    seen = [False] * (size * size)
    components: list[tuple[float, list[int]]] = []
    for start in range(size * size):
        if not active[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = True
        weight = 0.0
        cells: list[int] = []
        while stack:
            index = stack.pop()
            weight += scores[index]
            cells.append(index)
            y, x = divmod(index, size)
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < size and 0 <= nx < size:
                    nxt = ny * size + nx
                    if active[nxt] and not seen[nxt]:
                        seen[nxt] = True
                        stack.append(nxt)
        components.append((weight, cells))
    if not components:
        return active, None
    best_weight, best_cells = max(components, key=lambda item: item[0])
    mask = [False] * (size * size)
    for weight, cells in components:
        if weight >= best_weight * 0.10:
            for index in cells:
                mask[index] = True
    if len(best_cells) < size * size * 0.01:
        return mask, None
    # 生成候选区域用「最大团」的外框（背景道具/投影属于别的团，不撑大主体框）；
    # 判断压字用上面的并集掩码。
    xs = [index % size for index in best_cells]
    ys = [index // size for index in best_cells]
    low_x, high_x = min(xs), max(xs)
    low_y, high_y = min(ys), max(ys)
    if (high_x - low_x) < size * 0.08 or (high_y - low_y) < size * 0.08:
        return mask, None
    scale = canvas / size
    # 主体框外扩：2 格（缩略图坐标）+ 2.5% 画布——文字层的描边与立体厚度
    # 会超出字框，贴着框边画仍会视觉压到商品。
    pad_cells = 2
    pad = int(canvas * 0.025)
    box = (
        max(0, int((low_x - pad_cells) * scale) - pad),
        max(0, int((low_y - pad_cells) * scale) - pad),
        min(canvas, int((high_x + 1 + pad_cells) * scale) + pad),
        min(canvas, int((high_y + 1 + pad_cells) * scale) + pad),
    )
    return mask, box


def _subject_box(
    image: Image.Image, canvas: int, grid: list[int] | None = None, size: int = 96
) -> tuple[int, int, int, int] | None:
    return _text_subject_mask(image, canvas, grid, size)[1]


def _mask_coverage(
    box: tuple[int, int, int, int], mask: list[bool], canvas: int, size: int = 96
) -> float:
    """文字块（画布坐标）覆盖到商品掩码的比例；>2% 视为压到商品。"""
    x0 = max(0, min(size - 1, int(box[0] / canvas * size)))
    x1 = max(x0 + 1, min(size, int(box[2] / canvas * size)))
    y0 = max(0, min(size - 1, int(box[1] / canvas * size)))
    y1 = max(y0 + 1, min(size, int(box[3] / canvas * size)))
    total = 0
    hit = 0
    for y in range(y0, y1):
        base = y * size
        for x in range(x0, x1):
            total += 1
            if mask[base + x]:
                hit += 1
    return hit / max(1, total)


def _region_noise(grid: list[int], size: int, box: tuple[int, int, int, int], canvas: int) -> float:
    """区域内的平均边缘强度：越低越「空」，越适合压字。"""
    x0 = max(0, int(box[0] / canvas * size))
    x1 = min(size, max(x0 + 1, int(box[2] / canvas * size)))
    y0 = max(0, int(box[1] / canvas * size))
    y1 = min(size, max(y0 + 1, int(box[3] / canvas * size)))
    total = 0
    for y in range(y0, y1):
        base = y * size
        for x in range(x0, x1):
            total += grid[base + x]
    return total / max(1, (x1 - x0) * (y1 - y0))


def _text_areas(
    subject: tuple[int, int, int, int] | None, canvas: int, margin: int
) -> list[tuple[str, tuple[int, int, int, int]]]:
    """候选文字带：四条默认条带 + 主体之外的空白带，稍后按噪声与重叠筛选。"""
    band = int(canvas * 0.32)
    candidates: list[tuple[str, tuple[int, int, int, int]]] = [
        ("top", (margin, margin, canvas - margin, margin + band)),
        ("bottom", (margin, canvas - margin - band, canvas - margin, canvas - margin)),
        ("left", (margin, margin, margin + int(canvas * 0.30), canvas - margin)),
        ("right", (canvas - margin - int(canvas * 0.30), margin, canvas - margin, canvas - margin)),
    ]
    if subject is not None:
        sx0, sy0, sx1, sy1 = subject
        gap = int(canvas * 0.010)
        min_h = int(canvas * 0.10)
        min_w = int(canvas * 0.20)
        if sy0 - margin >= min_h:
            candidates.append(("top", (margin, margin, canvas - margin, sy0 - gap)))
        if canvas - margin - sy1 >= min_h:
            candidates.append(("bottom", (margin, sy1 + gap, canvas - margin, canvas - margin)))
        if sx0 - margin >= int(canvas * 0.28):
            candidates.append(("left", (margin, margin, sx0 - gap, canvas - margin)))
        if canvas - margin - sx1 >= int(canvas * 0.28):
            candidates.append(("right", (sx1 + gap, margin, canvas - margin, canvas - margin)))
        # 主体居中/偏大时，上下整条都会压到商品；退到商品侧上/侧下的角落，
        # 让标题贴在空白角上，而不是横跨商品。
        if sx0 - margin >= min_w:
            candidates.append(
                ("top-left", (margin, margin, sx0 - gap, margin + band))
            )
            candidates.append(
                (
                    "bottom-left",
                    (margin, canvas - margin - band, sx0 - gap, canvas - margin),
                )
            )
        if canvas - margin - sx1 >= min_w:
            candidates.append(
                ("top-right", (sx1 + gap, margin, canvas - margin, margin + band))
            )
            candidates.append(
                (
                    "bottom-right",
                    (sx1 + gap, canvas - margin - band, canvas - margin, canvas - margin),
                )
            )
    return candidates


def _overlap_ratio(box: tuple[int, int, int, int], subject: tuple[int, int, int, int] | None) -> float:
    if subject is None:
        return 0.0
    x0 = max(box[0], subject[0])
    y0 = max(box[1], subject[1])
    x1 = min(box[2], subject[2])
    y1 = min(box[3], subject[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    area = max(1, (box[2] - box[0]) * (box[3] - box[1]))
    return (x1 - x0) * (y1 - y0) / area


def _region_bg_diff(
    image: Image.Image, box: tuple[int, int, int, int], bg: tuple[int, int, int]
) -> float:
    """区域平均色与背景色的差：越低越像「干净背景」，越高越像「商品表面」。"""
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return 0.0
    crop = image.convert("RGB").crop((x0, y0, x1, y1)).resize((8, 8), Image.LANCZOS)
    values = list(crop.getdata())
    total = 0.0
    for pixel in values:
        total += (
            abs(pixel[0] - bg[0]) + abs(pixel[1] - bg[1]) + abs(pixel[2] - bg[2])
        ) / 3.0
    return total / max(1, len(values))


def _rank_text_areas(
    image: Image.Image,
    areas: list[tuple[str, tuple[int, int, int, int]]],
    grid: list[int],
    mask: list[bool],
    canvas: int,
) -> list[tuple[str, tuple[int, int, int, int]]]:
    """返回所有基本不覆盖商品像素的候选，按「最空」排序；用于逐块尝试放置标题。"""
    bg = _bg_color(image)
    safe = [item for item in areas if _mask_coverage(item[1], mask, canvas) <= 0.02]

    def cost(item: tuple[str, tuple[int, int, int, int]]) -> float:
        return _region_noise(grid, 96, item[1], canvas) + _region_bg_diff(image, item[1], bg)

    safe.sort(key=cost)
    return safe


def _fit_area(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    path: str,
    base: int,
    minimum: int,
    box: tuple[int, int, int, int],
    max_lines: int,
) -> tuple[list[str], ImageFont.ImageFont, int]:
    """在指定区域内自适应字号：先缩字号，直到行数与总高都能放进区域。"""
    x0, y0, x1, y1 = box
    width = max(1, x1 - x0)
    height = max(1, y1 - y0)
    size = base
    words = str(text or "").split()
    while size > minimum:
        font = _font(size, path)
        # 单词本身超宽时 _wrap 会硬切字符（"Comfor t"），先缩字号保证整词可放。
        if words and max(draw.textlength(word, font=font) for word in words) > width:
            size = int(size * 0.88)
            continue
        lines = _wrap(draw, text, font, width)
        ascender = draw.textbbox((0, 0), "Hg", font=font)
        line_h = int((ascender[3] - ascender[1]) * 1.10)
        if len(lines) <= max_lines and line_h * len(lines) <= height:
            return lines, font, line_h
        size = int(size * 0.88)
    font = _font(minimum, path)
    lines = _wrap(draw, text, font, width)[:max_lines]
    ascender = draw.textbbox((0, 0), "Hg", font=font)
    return lines, font, int((ascender[3] - ascender[1]) * 1.10)


def _draw_overlay_text(
    image: Image.Image, plan: DesignPlan, canvas: int
) -> tuple[Image.Image, str]:
    """在 AI 直出图上压文字：先找主体、再挑最空的区域，字号自适应，绝不压商品。

    返回 (新图, 标题所在区域) —— 区域名给调用方决定标签放另一边，避免互相挤。
    """
    margin = int(canvas * 0.062)
    grid = _edge_grid(image)
    mask, subject = _text_subject_mask(image, canvas, grid)
    areas = _text_areas(subject, canvas, margin)
    candidates = _rank_text_areas(image, areas, grid, mask, canvas)

    draw = ImageDraw.Draw(image)
    headline = str(plan.copy.get("headline", "")).strip()
    subline = str(plan.copy.get("subline", "")).strip()
    title_path = plan.fonts.get("title", "")
    body_path = plan.fonts.get("subtitle", "") or title_path
    stroke = max(2, canvas // 520)
    depth = max(4, canvas // 220)

    name = "none"
    box = (0, 0, 0, 0)
    lines: list[str] = []
    font = None
    line_h = 0
    text_top = 0
    text_h = 0
    if headline:
        # 逐个安全候选尝试：字号缩到位后，再用「含描边+立体厚度」的真实文字块
        # 复核与主体重叠；都不行就不画标题，绝不把字盖在商品上。
        for candidate_name, candidate_box in candidates:
            x0, y0, x1, y1 = candidate_box
            wide = candidate_name not in ("left", "right")
            base = int(canvas * (0.082 if wide else 0.058))
            minimum = int(canvas * (0.036 if wide else 0.030))
            inner = (
                x0 + stroke,
                y0 + stroke,
                x1 - stroke,
                max(y0 + stroke, y1 - stroke - depth),
            )
            if inner[2] - inner[0] < int(canvas * 0.10):
                continue
            if inner[3] - inner[1] < int(canvas * 0.035):
                continue
            for scale in (1.0, 0.88, 0.78):
                size = max(minimum, int(base * scale))
                cand_lines, cand_font, cand_line_h = _fit_area(
                    draw,
                    headline,
                    path=title_path,
                    base=size,
                    minimum=minimum,
                    box=inner,
                    max_lines=3 if wide else 4,
                )
                cand_h = cand_line_h * len(cand_lines)
                max_w = max(
                    (draw.textlength(line, font=cand_font) for line in cand_lines),
                    default=0,
                )
                block_w = min(inner[2] - inner[0], int(max_w) + stroke * 2)
                if candidate_name in ("bottom", "bottom-left", "bottom-right"):
                    top = y1 - cand_h - depth
                elif candidate_name in ("left", "right"):
                    top = y0 + max(0, (y1 - y0 - cand_h) // 2)
                else:
                    top = y0
                block = (int(x0), int(top), int(x0 + block_w), int(top + cand_h + depth))
                if block[3] > canvas - margin or block[2] > canvas - margin:
                    continue
                if _mask_coverage(block, mask, canvas) > 0.02:
                    continue
                name = candidate_name
                box = candidate_box
                lines = cand_lines
                font = cand_font
                line_h = cand_line_h
                text_top = int(top)
                text_h = cand_h
                break
            if name != "none":
                break
    if name == "none" or font is None:
        return image, "none"

    x0, y0, x1, y1 = box
    y = text_top

    light_bg = _region_brightness(
        image, (x0, max(0, y - 4), x1, min(canvas, y + text_h + 4))
    ) >= 138
    ink = (22, 22, 24) if light_bg else (255, 255, 255)
    stroke_fill = (255, 255, 255) if light_bg else (0, 0, 0)
    stroke = max(2, canvas // 520)
    depth = max(4, canvas // 220)

    for line in lines:
        image = _text_3d(
            image, (x0, y), line, font, ink,
            depth=depth, shadow_alpha=100 if light_bg else 120,
        )
        y += line_h
    draw = ImageDraw.Draw(image)

    if subline:
        # 副句只在同区还有余量时才画；余量不够就整条省略，避免抢主视觉。
        gap = int(canvas * 0.012)
        if name == "bottom":
            sub_box = (x0, y0, x1, max(y0, y1 - text_h - gap))
        else:
            sub_box = (x0, y + gap, x1, y1)
        if sub_box[3] - sub_box[1] >= int(canvas * 0.045):
            sub_lines, sub_font, sub_line_h = _fit_area(
                draw, subline,
                path=body_path,
                base=int(canvas * 0.030), minimum=int(canvas * 0.018),
                box=sub_box, max_lines=2,
            )
            sub_top = (
                sub_box[3] - sub_line_h * len(sub_lines)
                if name == "bottom"
                else sub_box[1]
            )
            for line in sub_lines:
                draw.text(
                    (x0, sub_top), line, font=sub_font, fill=ink,
                    stroke_width=max(1, stroke - 1), stroke_fill=stroke_fill,
                )
                sub_top += sub_line_h
    return image, name


def compose_overlay(
    photo: bytes | None,
    plan: DesignPlan,
    *,
    canvas: int = CANVAS_SIZE,
    grade: str | None = None,
) -> bytes:
    """路线 A 主图/场景通用：AI 直出整图 + 本地文字与标签层（零抠图）。"""
    if not photo:
        return b""
    try:
        source = Image.open(BytesIO(photo)).convert("RGB")
    except (OSError, ValueError):
        return b""
    image = _cover(source, canvas, canvas)
    image = apply_grade(image, grade or grade_for(plan))
    image, text_area = _draw_overlay_text(image, plan, canvas)
    tag = plan.component_refs.get(ROLE_TAG)
    image = _draw_tag(
        image, plan, canvas, _pill_texture(_load_rgba(tag.path) if tag else None),
        corner="top" if text_area.startswith("bottom") else "bottom",
    )
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()


def compose_clean_main(
    plan: DesignPlan,
    photo: bytes | None,
    *,
    canvas: int = CANVAS_SIZE,
    grade: str | None = None,
) -> bytes:
    """出「干净主图」（JPEG 字节）。``photo`` 是商品白底照；None 时只拼底图+文案。"""
    base = _load_rgb(plan.background_ref)
    if base is None:
        base = Image.new("RGB", (canvas, canvas), (246, 244, 240))
    image = _cover(base, canvas, canvas)

    components = plan.component_refs
    style = plan.visual_style

    # 氛围层压在主体下方：商品保持原色，只让背景更有光感
    atmos = components.get(ROLE_ATMOS)
    atmos_rgba = _load_rgba(atmos.path) if atmos else None
    image = _overlay_full(
        image, atmos_rgba, alpha=atmos.suggest_alpha * 0.34 if atmos else 0.0, screen=True
    )
    prop = components.get(ROLE_PROP)
    prop_rgba = _load_rgba(prop.path) if prop else None
    if prop_rgba is not None and prop_rgba is not atmos_rgba:
        image = _overlay_full(
            image, prop_rgba, alpha=prop.suggest_alpha * 0.10, screen=False
        )

    subject = _extract(photo) if photo else None
    title_box = _title_box(plan, canvas)
    top_limit = title_box[3] + int(canvas * 0.03) if title_box else 0
    if subject is not None:
        image = _place_subject(image, subject, plan.product_anchor, top_limit=top_limit)
    else:
        image = _photo_card(image, photo, plan.product_anchor, top_limit=top_limit)


    image = _draw_title(image, plan, canvas)

    tag = components.get(ROLE_TAG)
    image = _draw_tag(image, plan, canvas, _pill_texture(_load_rgba(tag.path) if tag else None))

    image = apply_grade(image, grade or grade_for(plan))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 细节图：真实裁切 + 编号锚点 + 每点英文介绍
# ─────────────────────────────────────────────────────────────────────────────
# 规则版的英文卖点短句（按序轮换；接豆包后由 refine_with_model 覆盖为真实卖点）。
_DETAIL_NOTES: tuple[str, ...] = (
    "Clean finish and tight tolerance, checked one by one.",
    "Built to hold up to daily use, easy to keep clean.",
    "Balanced weight and grip, made for real handling.",
)


def _square_thumb(image: Image.Image) -> Image.Image:
    """中心裁成正方形：轮播图多为 1:1/3:4，细节图左栏的小图框必须方图才不留白边。"""
    image = image.convert("RGB")
    width, height = image.size
    side = max(1, min(width, height))
    left = (width - side) // 2
    top = (height - side) // 2
    return image.crop((left, top, left + side, top + side))


def _detail_slices(subject: Image.Image | None, photo: bytes | None, count: int = 3) -> list[Image.Image]:
    """在商品上取 count 个**方形特写窗口**（真实裁切，互不重叠、都落在实体上）。

    早期做法是把商品沿长轴切成长条再压成方形，横向商品会被压成碎片；只沿长轴
    滑窗又会因为窗口大、偏移小而裁出三张几乎一样的图。这里改成：
      1. 窗口边长取短边的 ~62%（比例不变形）；
      2. 在整幅商品上铺候选网格，按「实体占比（有 alpha）/ 纹理方差（无 alpha）」打分；
      3. 贪心取分最高且与已选窗口中心距 ≥ 0.8 个窗口的位置，保证三块互不重复。
    """
    source = subject
    if source is None and photo:
        try:
            source = Image.open(BytesIO(photo)).convert("RGB")
        except (OSError, ValueError):
            source = None
    if source is None:
        return []
    width, height = source.size
    if width < 64 or height < 64:
        return []

    side = max(48, int(min(width, height) * 0.50))
    side = min(side, width, height)
    step = max(8, side // 4)

    # 打分用小图（1/8），避免在 1400² 上做上万次像素遍历。
    scale = 8
    sw, sh = max(8, width // scale), max(8, height // scale)
    if source.mode == "RGBA":
        probe = source.getchannel("A").resize((sw, sh), Image.LANCZOS)
        solid = True
    else:
        probe = source.convert("L").resize((sw, sh), Image.LANCZOS)
        solid = False
    pixels = probe.load()

    def score(x: int, y: int) -> float:
        x0, y0 = int(x * sw / width), int(y * sh / height)
        x1 = min(sw, max(x0 + 1, int((x + side) * sw / width)))
        y1 = min(sh, max(y0 + 1, int((y + side) * sh / height)))
        values = [pixels[xx, yy] for yy in range(y0, y1) for xx in range(x0, x1)]
        if not values:
            return 0.0
        if solid:
            return sum(1 for v in values if v >= 128) / len(values)
        mean = sum(values) / len(values)
        return (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5

    candidates = [
        (x, y)
        for y in range(0, max(1, height - side + 1), step)
        for x in range(0, max(1, width - side + 1), step)
    ]
    scored = sorted(((score(x, y), x, y) for x, y in candidates), reverse=True)

    min_dist = side * 0.8
    chosen: list[tuple[int, int]] = []
    for _score, x, y in scored:
        if len(chosen) >= count:
            break
        if all(abs(x - cx) >= min_dist or abs(y - cy) >= min_dist for cx, cy in chosen):
            chosen.append((x, y))
    # 候选不足（小图）时放宽间距补齐
    for _score, x, y in scored:
        if len(chosen) >= count:
            break
        if (x, y) not in chosen:
            chosen.append((x, y))

    return [source.crop((x, y, x + side, y + side)) for x, y in chosen[:count]]


def _rounded_paste(
    base: Image.Image,
    image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int,
) -> Image.Image:
    """把裁切图按「等比 contain」放进圆角框（带柔和投影），不压变形。"""
    x0, y0, x1, y1 = box
    width, height = max(1, x1 - x0), max(1, y1 - y0)
    rgba = image.convert("RGBA")
    scale = min(width / max(1, rgba.width), height / max(1, rgba.height))
    fitted = rgba.resize(
        (max(1, int(rgba.width * scale)), max(1, int(rgba.height * scale))), Image.LANCZOS
    )
    offset = ((width - fitted.width) // 2, (height - fitted.height) // 2)

    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, height - 1], radius=radius, fill=255)
    if fitted.getchannel("A").getextrema()[0] < 255:
        # 抠图主体：圆角卡与主体 alpha 取交集，透明区仍透出底色
        inner = Image.new("L", (width, height), 0)
        inner.paste(fitted.getchannel("A"), offset)
        mask = ImageChops.multiply(mask, inner)

    shadow = Image.new("L", base.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle(
        [x0 + 3, y0 + 8, x1 + 3, y1 + 8], radius=radius, fill=64
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(8, radius // 2)))
    shade = Image.new("RGBA", base.size, (18, 16, 14, 0))
    shade.putalpha(shadow)
    base = Image.alpha_composite(base.convert("RGBA"), shade)

    # 浅灰卡底：白色商品贴在浅底上才有轮廓（否则和白底糊成一片）
    plate = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(plate).rounded_rectangle(
        [0, 0, width - 1, height - 1], radius=radius, fill=(234, 233, 229, 255)
    )
    base.paste(plate, (x0, y0), plate)

    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer.paste(fitted, offset, fitted)
    base.paste(layer, (x0, y0), mask)
    return base.convert("RGB")


def _draw_badge(
    image: Image.Image,
    center: tuple[int, int],
    radius: int,
    number: int,
    accent: tuple[int, int, int],
    font_path: str,
) -> Image.Image:
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy = center
    draw.ellipse(
        [cx - radius, cy - radius, cx + radius, cy + radius],
        fill=(*accent, 246),
        outline=(255, 255, 255, 230),
        width=max(2, radius // 8),
    )
    font = _font(int(radius * 1.15), font_path)
    text = str(number)
    width = draw.textlength(text, font=font)
    draw.text(
        (cx - width / 2, cy - getattr(font, "size", radius) * 0.62),
        text,
        font=font,
        fill=(255, 255, 255, 255),
    )
    return Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")


def _compose_detail_classic(
    plan: DesignPlan,
    photo: bytes | None,
    *,
    canvas: int = CANVAS_SIZE,
    points: int = 3,
    grade: str | None = None,
) -> bytes:
    """出「细节图」：真实裁切 ≥3 处 + 编号锚点 + 每点英文介绍（JPEG 字节）。"""
    background = _load_rgb(plan.background_ref)
    if background is not None:
        base = _cover(background, canvas, canvas).filter(ImageFilter.GaussianBlur(24))
        wash = Image.new("RGB", (canvas, canvas), (250, 249, 247))
        image = Image.blend(base, wash, 0.86)  # 底图只留一点色温，保证文字可读
    else:
        image = Image.new("RGB", (canvas, canvas), (249, 248, 246))

    accent = plan.visual_style.accent
    title_path = plan.fonts.get("title", "")
    body_path = plan.fonts.get("subtitle", "") or title_path
    ink = (24, 26, 31)
    muted = (108, 112, 118)

    draw = ImageDraw.Draw(image)
    margin = int(canvas * 0.062)

    # 顶部：眉标 + 标题
    eyebrow_font = _font(max(14, int(canvas * 0.021)), body_path)
    draw.text((margin, int(canvas * 0.052)), "PRODUCT DETAILS", font=eyebrow_font, fill=accent)

    headline = str(plan.copy.get("headline", "")).strip() or plan.suite.label
    lines, font = _fit(
        draw, headline,
        path=title_path, base_size=int(canvas * 0.052), min_size=int(canvas * 0.030),
        max_width=canvas - margin * 2, max_lines=1,
    )
    draw.text((margin, int(canvas * 0.080)), lines[0], font=font, fill=ink)

    labels = list(plan.detail_labels) or ["Detail"]
    subject = _extract(photo) if photo else None
    slices = _detail_slices(subject, photo, points)
    if not slices:
        image = _draw_title(image, plan, canvas)
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=92, optimize=True)
        return buffer.getvalue()

    count = min(points, len(slices))
    top = int(canvas * 0.175)
    bottom = int(canvas * 0.955)
    row_h = (bottom - top) // count
    gap = int(row_h * 0.14)
    card_side = row_h - gap
    text_x = margin + card_side + int(canvas * 0.038)
    text_w = canvas - margin - text_x

    for index in range(count):
        row_top = top + index * row_h
        card_top = row_top + gap // 2
        box = (margin, card_top, margin + card_side, card_top + card_side)
        image = _rounded_paste(image, slices[index], box, radius=int(canvas * 0.018))

        badge_r = int(canvas * 0.024)
        image = _draw_badge(
            image,
            (box[0] + int(badge_r * 0.55), box[1] + int(badge_r * 0.55)),
            badge_r,
            index + 1,
            accent,
            title_path,
        )

        label = str(labels[index] if index < len(labels) else f"Detail {index + 1}")
        draw = ImageDraw.Draw(image)
        label_lines, label_font = _fit(
            draw, label,
            path=title_path, base_size=int(canvas * 0.036), min_size=int(canvas * 0.022),
            max_width=text_w, max_lines=1,
        )
        label_y = card_top + int(card_side * 0.22)
        draw.text((text_x, label_y), label_lines[0], font=label_font, fill=ink)

        note = (
            plan.detail_notes[index]
            if index < len(plan.detail_notes)
            else _DETAIL_NOTES[index % len(_DETAIL_NOTES)]
        )
        note_lines, note_font = _fit(
            draw, note,
            path=body_path, base_size=int(canvas * 0.024), min_size=int(canvas * 0.017),
            max_width=text_w, max_lines=3,
        )
        note_y = label_y + int(getattr(label_font, "size", 40) * 1.5)
        note_h = int(getattr(note_font, "size", 24) * 1.42)
        for line in note_lines:
            draw.text((text_x, note_y), line, font=note_font, fill=muted)
            note_y += note_h

        # 分隔线（最后一行不画）
        if index < count - 1:
            line_y = row_top + row_h - gap // 2
            draw.line(
                [(margin, line_y), (canvas - margin, line_y)],
                fill=(226, 224, 220), width=max(1, canvas // 900),
            )

    image = apply_grade(image, grade or grade_for(plan))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()


def compose_detail(
    plan: DesignPlan,
    photo: bytes | None,
    *,
    canvas: int = CANVAS_SIZE,
    points: int = 3,
    grade: str | None = None,
    inserts: Sequence[bytes] | None = None,
    labels: Sequence[str] | None = None,
    notes: Sequence[str] | None = None,
) -> bytes:
    """细节图「纵向对分」版式：左栏区块截图 + 文字，右栏整幅纯图。

    左栏（约 42%）：眉标 + 立体标题 + 3 行「圆角小图 + 编号 + 部位名 + 卖点句」；
    右栏（约 58%）：AI 特写整图，不压任何文字，让材质本身说话。
    ``inserts`` 给出时左栏小图直接用它（轮播最后 3 张 AI 图），``labels``/``notes``
    为按这些图实际内容写的英文描述；缺省仍走商品原图真实裁切。
    没有可用裁切时退回 ``_compose_detail_classic``（整幅浅底版式）。
    """
    labels = list(labels or plan.detail_labels) or ["Detail"]
    subject = _extract(photo) if photo else None
    if inserts:
        slices = []
        for content in list(inserts)[:points]:
            try:
                slices.append(_square_thumb(Image.open(BytesIO(content))))
            except (OSError, ValueError):
                continue
        if len(slices) < points:
            # 轮播可用图不足 3 张时用商品原图真实裁切补齐，版式不塌。
            slices.extend(_detail_slices(subject, photo, points)[len(slices):])
    else:
        slices = _detail_slices(subject, photo, points)
    if not slices:
        return _compose_detail_classic(plan, photo, canvas=canvas, points=points, grade=grade)

    left_w = int(canvas * 0.42)
    image = Image.new("RGB", (canvas, canvas), (250, 249, 247))

    # 右栏：整幅纯图（真实商品原图，等比放入不裁切，绝不用 AI 重绘微距）
    if photo:
        try:
            source = Image.open(BytesIO(photo)).convert("RGB")
            image.paste(
                _fit_contain(
                    source, canvas - left_w, canvas,
                    fill=source.getpixel((2, 2)),
                ),
                (left_w, 0),
            )
        except (OSError, ValueError):
            pass
    draw = ImageDraw.Draw(image)
    draw.line(
        [(left_w, 0), (left_w, canvas)],
        fill=(226, 224, 220), width=max(2, canvas // 700),
    )

    margin = int(canvas * 0.052)
    content_w = left_w - margin * 2
    accent = plan.visual_style.accent
    title_path = plan.fonts.get("title", "")
    body_path = plan.fonts.get("subtitle", "") or title_path
    ink = (24, 26, 31)
    muted = (108, 112, 118)

    eyebrow_font = _font(max(13, int(canvas * 0.019)), body_path)
    draw.text((margin, int(canvas * 0.050)), "PRODUCT DETAILS", font=eyebrow_font, fill=accent)

    headline = str(plan.copy.get("headline", "")).strip() or plan.suite.label
    lines, title_font = _fit(
        draw, headline,
        path=title_path, base_size=int(canvas * 0.047), min_size=int(canvas * 0.030),
        max_width=content_w, max_lines=2,
    )
    y = int(canvas * 0.078)
    line_h = int(getattr(title_font, "size", 60) * 1.16)
    for line in lines:
        image = _text_3d(
            image, (margin, y), line, title_font, ink,
            depth=max(2, canvas // 420), shadow_alpha=70,
        )
        y += line_h
    draw = ImageDraw.Draw(image)

    count = min(points, len(slices))
    top = y + int(canvas * 0.040)
    bottom = int(canvas * 0.952)
    row_h = (bottom - top) // count
    thumb = int(min(row_h * 0.64, content_w * 0.36))
    text_x = margin + thumb + int(canvas * 0.026)
    text_w = left_w - margin - text_x

    for index in range(count):
        row_top = top + index * row_h
        thumb_top = row_top + (row_h - thumb) // 2
        box = (margin, thumb_top, margin + thumb, thumb_top + thumb)
        image = _rounded_paste(image, slices[index], box, radius=int(canvas * 0.014))
        image = _draw_badge(
            image,
            (box[0] + int(canvas * 0.013), box[1] + int(canvas * 0.013)),
            int(canvas * 0.020),
            index + 1,
            accent,
            title_path,
        )

        label = str(labels[index] if index < len(labels) else f"Detail {index + 1}")
        draw = ImageDraw.Draw(image)
        label_lines, label_font = _fit(
            draw, label,
            path=title_path, base_size=int(canvas * 0.030), min_size=int(canvas * 0.019),
            max_width=text_w, max_lines=1,
        )
        label_y = row_top + int(row_h * 0.20)
        draw.text((text_x, label_y), label_lines[0], font=label_font, fill=ink)

        note = (
            notes[index]
            if notes and index < len(notes)
            else plan.detail_notes[index]
            if index < len(plan.detail_notes)
            else _DETAIL_NOTES[index % len(_DETAIL_NOTES)]
        )
        note_lines, note_font = _fit(
            draw, note,
            path=body_path, base_size=int(canvas * 0.021), min_size=int(canvas * 0.015),
            max_width=text_w, max_lines=3,
        )
        note_y = label_y + int(getattr(label_font, "size", 40) * 1.55)
        note_h = int(getattr(note_font, "size", 22) * 1.42)
        for line in note_lines:
            draw.text((text_x, note_y), line, font=note_font, fill=muted)
            note_y += note_h

        if index < count - 1:
            line_y = row_top + row_h - int(row_h * 0.05)
            draw.line(
                [(margin, line_y), (left_w - margin, line_y)],
                fill=(230, 228, 224), width=max(1, canvas // 1000),
            )

    image = apply_grade(image, grade or grade_for(plan))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 使用场景图：AI 真实场景底 + 确定性信息带（只做排版，不重绘商品）
# ─────────────────────────────────────────────────────────────────────────────
def _scrim(image: Image.Image, *, edge: str, height_ratio: float, strength: int = 190) -> Image.Image:
    """在顶部/底部压一条线性渐变遮罩，保证白字在任何场景图上都可读。"""
    width, height = image.size
    band = max(1, int(height * height_ratio))
    ramp = Image.new("L", (1, band), 0)
    for y in range(band):
        t = y / max(1, band - 1)
        ramp.putpixel((0, y), int(strength * (t if edge == "bottom" else 1 - t)))
    ramp = ramp.resize((width, band), Image.BILINEAR)
    mask = Image.new("L", (width, height), 0)
    mask.paste(ramp, (0, height - band) if edge == "bottom" else (0, 0))
    shade = Image.new("RGB", (width, height), (12, 12, 14))
    return Image.composite(shade, image, mask)


def _circular_inset(
    image: Image.Image,
    source: bytes,
    *,
    diameter: int,
    center: tuple[int, int],
) -> Image.Image:
    """把一张原详情图裁成圆形画中画（白描边 + 柔影）贴到场景图上。"""
    try:
        photo = Image.open(BytesIO(source)).convert("RGB")
    except (OSError, ValueError):
        return image
    size = max(32, int(diameter))
    square = _cover(photo, size, size)
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)

    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    layer.paste(square, (0, 0), mask)
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow.paste((0, 0, 0, 120), (0, 0), mask)
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(3, size // 26)))

    left = int(center[0] - size / 2)
    top = int(center[1] - size / 2)
    composite = Image.new("RGBA", image.size, (0, 0, 0, 0))
    composite.alpha_composite(shadow, (left + max(2, size // 55), top + max(3, size // 40)))
    composite.alpha_composite(layer, (left, top))
    result = Image.alpha_composite(image.convert("RGBA"), composite).convert("RGB")

    ring = max(3, int(size * 0.018))
    ImageDraw.Draw(result).ellipse(
        (left - ring, top - ring, left + size + ring, top + size + ring),
        outline=(255, 255, 255),
        width=ring,
    )
    return result


def _scene_sticker(
    image: Image.Image,
    plan: DesignPlan,
    *,
    center: tuple[int, int],
    size: int,
) -> Image.Image:
    """在每个画中画边缘压一枚素材库贴纸（ROLE_TAG 实心区），不写文字。"""
    tag = plan.component_refs.get(ROLE_TAG)
    texture = _pill_texture(_load_rgba(tag.path) if tag else None)
    if texture is None:
        return image
    sticker = texture.copy()
    sticker.thumbnail((max(24, size), max(24, size)), Image.LANCZOS)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    layer.alpha_composite(
        sticker,
        (int(center[0] - sticker.width / 2), int(center[1] - sticker.height / 2)),
    )
    return Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")


def _compose_scene_inserts(
    image: Image.Image,
    plan: DesignPlan,
    inserts: Sequence[tuple[bytes, str]],
    *,
    canvas: int,
) -> Image.Image:
    """把原详情图场景照拼成圆形画中画。

    - 3 张且原图宽高比规整一致 → 底部一排 3 个等大圆；
    - 尺寸不一致 → 鱼泡式散列，大小不同，不追求对齐；
    - 每张配英文识图描述（无描述时用套装场景句兜底）。
    """
    shots = [
        (bytes(data), str(caption or "").strip())
        for data, caption in (inserts or [])
        if data
    ][:3]
    if not shots:
        return image

    ratios: list[float] = []
    for data, _ in shots:
        try:
            with Image.open(BytesIO(data)) as opened:
                width, height = opened.size
            ratios.append(max(width, height) / max(1, min(width, height)))
        except (OSError, ValueError):
            ratios.append(1.0)
    even = len(shots) == 3 and (max(ratios) - min(ratios) <= 0.25)

    if even:
        diameter = int(canvas * 0.185)
        gap = int(canvas * 0.055)
        total = diameter * 3 + gap * 2
        start = (canvas - total) // 2
        centers = [
            (start + diameter // 2 + index * (diameter + gap), int(canvas * 0.545))
            for index in range(3)
        ]
        sizes = [diameter] * 3
    else:
        centers = [
            (int(canvas * 0.235), int(canvas * 0.300)),
            (int(canvas * 0.725), int(canvas * 0.265)),
            (int(canvas * 0.505), int(canvas * 0.575)),
        ][: len(shots)]
        sizes = [int(canvas * 0.190), int(canvas * 0.215), int(canvas * 0.170)][: len(shots)]

    for index, (data, _) in enumerate(shots):
        center = centers[index]
        size = sizes[index]
        image = _circular_inset(image, data, diameter=size, center=center)
        image = _scene_sticker(
            image,
            plan,
            center=(int(center[0] + size * 0.40), int(center[1] + size * 0.38)),
            size=int(size * 0.30),
        )

    draw = ImageDraw.Draw(image)
    caption_path = plan.fonts.get("subtitle", "")
    for index, (_, caption) in enumerate(shots):
        text = caption or scene_caption(plan.suite.key)
        if not text:
            continue
        center = centers[index]
        size = sizes[index]
        lines, font = _fit(
            draw,
            text,
            path=caption_path,
            base_size=int(canvas * 0.018),
            min_size=int(canvas * 0.013),
            max_width=int(size * 1.2),
            max_lines=2,
        )
        line_h = int(getattr(font, "size", 24) * 1.28)
        y = int(center[1] + size / 2 + canvas * 0.018)
        for line in lines:
            width = draw.textlength(line, font=font)
            x = int(center[0] - width / 2)
            image = _text_3d(
                image, (x, y), line, font, (255, 255, 255),
                depth=max(2, canvas // 700), shadow_alpha=150,
            )
            draw = ImageDraw.Draw(image)
            y += line_h
    return image


def compose_scene(
    plan: DesignPlan,
    scene_photo: bytes | None,
    *,
    inserts: Sequence[tuple[bytes, str]] | None = None,
    canvas: int = CANVAS_SIZE,
    grade: str | None = None,
) -> bytes:
    """出「使用场景图」：AI 场景直出 + 底部信息带（英文场景小标题 + 商品名）。

    ``scene_photo`` 为 AI 生成的真实场景图（只露手/佩戴部位）。没给时退回
    「资源库底图 + 标题卡」的干净版，保证任何情况下都有图。
    ``inserts`` 为原详情图复用的圆形画中画 ``(图片字节, 英文识图描述)``。
    """
    source: Image.Image | None = None
    if scene_photo:
        try:
            source = Image.open(BytesIO(scene_photo)).convert("RGB")
        except (OSError, ValueError):
            source = None

    if source is not None:
        image = _cover(source, canvas, canvas)
        image = apply_grade(image, grade or grade_for(plan))
        image = _scrim(image, edge="bottom", height_ratio=0.34)
        image = _scrim(image, edge="top", height_ratio=0.14, strength=120)
        ink = (255, 255, 255)
        caption_y = int(canvas * 0.80)
    else:
        base = _load_rgb(plan.background_ref)
        image = (
            _cover(base, canvas, canvas)
            if base is not None
            else Image.new("RGB", (canvas, canvas), (246, 244, 240))
        )
        image = _draw_title(image, plan, canvas)
        ink = (24, 26, 31)
        caption_y = int(canvas * 0.86)

    if inserts:
        image = _compose_scene_inserts(image, plan, inserts, canvas=canvas)
    draw = ImageDraw.Draw(image)
    margin = int(canvas * 0.062)

    caption_font = _font(max(14, int(canvas * 0.023)), plan.fonts.get("subtitle", ""))
    draw.text((margin, caption_y), scene_caption(plan.suite.key), font=caption_font, fill=ink)

    headline = str(plan.copy.get("headline", "")).strip()
    if headline:
        lines, font = _fit(
            draw,
            headline,
            path=plan.fonts.get("title", ""),
            base_size=int(canvas * 0.046),
            min_size=int(canvas * 0.026),
            max_width=canvas - margin * 2,
            max_lines=1,
        )
        draw.text((margin, caption_y + int(canvas * 0.036)), lines[0], font=font, fill=ink)

    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 拼接详情图：把已出的图竖排拼成一张长图（顶部标题条 + 细分隔线）
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# 结构保真：细长/铰接商品（钳子、撬棍、剪刀）生成后择优
# ─────────────────────────────────────────────────────────────────────────────
_RISKY_WORDS = (
    "pliers", "plier", "wrench", "crowbar", "pry bar", "scissors", "scissor", "shear",
    "saw", "knife", "cutter", "clamp", "tweezers", "screwdriver", "tongs", "forceps",
    "spanner", "clipper", "pincer", "钳", "剪", "扳手", "撬棍", "刀具", "锯", "镊", "夹钳",
)


def subject_signature(photo: bytes | None) -> tuple[float, float] | None:
    """商品结构签名：返回 (长宽比, 主体面积占比)，用于两次生成之间比「谁更像原图」。"""
    if not photo:
        return None
    try:
        image = Image.open(BytesIO(photo)).convert("RGB")
    except (OSError, ValueError):
        return None
    side = 512
    image = _cover(image, side, side)
    box = _subject_box(image, side)
    if box is None:
        return None
    width = max(1, box[2] - box[0])
    height = max(1, box[3] - box[1])
    ratio = max(width, height) / max(1, min(width, height))
    return (ratio, (width * height) / float(side * side))


def risky_design_shape(title: str, photo: bytes | None) -> bool:
    """细长（长宽比 ≥2.2）或铰接类商品：值得多花一次生图做择优。"""
    text = str(title or "").lower()
    if any(word in text for word in _RISKY_WORDS):
        return True
    signature = subject_signature(photo)
    return bool(signature and signature[0] >= 2.2)


def _subject_mask(image) -> "object":
    """从 RGB ndarray 里分离商品：GrabCut（中心矩形为前景先验）+ 最大连通域。"""
    import cv2  # noqa: PLC0415 - 可选依赖，只在择优时加载
    import numpy as np

    height, width = image.shape[:2]
    mask = np.zeros((height, width), np.uint8)
    rectangle = (
        int(width * 0.08), int(height * 0.08),
        int(width * 0.84), int(height * 0.84),
    )
    background = np.zeros((1, 65), np.float64)
    foreground = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(
            image, mask, rectangle, background, foreground, 3, cv2.GC_INIT_WITH_RECT
        )
    except cv2.error:
        return None
    binary = np.where(
        (mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0
    ).astype(np.uint8)
    kernel = np.ones((5, 5), np.uint8)
    binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel, iterations=2)
    binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel, iterations=1)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    if count <= 1:
        return None
    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    area = int(stats[index, cv2.CC_STAT_AREA])
    # 太小（没分出来）或太大（把背景也当成商品）都不算有效签名
    if area < 0.02 * width * height or area > 0.88 * width * height:
        return None
    return ((labels == index).astype(np.uint8) * 255)


def _skeleton_counts(mask) -> tuple[int, int]:
    """骨架端点/分支点数量：钳子正常为「4 端点（2 手柄 + 2 钳口）+ 1 枢轴分支」，
    多一根把手会变成 5-6 端点、2 个分支，可据此判断结构被改。"""
    try:
        import cv2  # noqa: PLC0415
        import numpy as np
        from skimage.morphology import skeletonize  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return (0, 0)
    skeleton = skeletonize(mask > 0).astype(np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    neighbors = cv2.filter2D(skeleton, -1, kernel) - skeleton
    endpoints_img = ((skeleton > 0) & (neighbors == 1)).astype(np.uint8)
    branches_img = ((skeleton > 0) & (neighbors >= 3)).astype(np.uint8)

    def _clusters(image) -> int:
        count, _, stats, _ = cv2.connectedComponentsWithStats(image, 8)
        return sum(1 for index in range(1, count) if stats[index, cv2.CC_STAT_AREA] >= 1)

    return _clusters(endpoints_img), _clusters(branches_img)


def _shape_signature(photo: bytes | None) -> dict | None:
    """商品结构签名：轮廓、长宽比、对称度、面积占比（供 shape_match_score 用）。"""
    if not photo:
        return None
    try:
        import cv2  # noqa: PLC0415
        import numpy as np

        array = cv2.imdecode(
            np.frombuffer(photo, dtype=np.uint8), cv2.IMREAD_COLOR
        )
    except Exception:  # noqa: BLE001 - 没装 cv2 时整体降级为长宽比校验
        return None
    if array is None:
        return None
    if max(array.shape[:2]) > 640:
        scale = 640 / max(array.shape[:2])
        array = cv2.resize(
            array, (int(array.shape[1] * scale), int(array.shape[0] * scale)),
            interpolation=cv2.INTER_AREA,
        )
    mask = _subject_mask(array)
    if mask is None:
        return None
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    (_, _), (side_a, side_b), _ = cv2.minAreaRect(contour)
    height, width = mask.shape[:2]
    # 对称度：原图、水平翻转、垂直翻转三种摆放下取最大 IoU（管住「一只手柄长一只手柄短」）
    solid = mask > 0
    symmetry = 0.0
    for flipped in (mask, cv2.flip(mask, 1), cv2.flip(mask, 0)):
        target = flipped > 0
        union = int((solid | target).sum())
        if union:
            symmetry = max(symmetry, int((solid & target).sum()) / union)
    endpoints, branches = _skeleton_counts(mask)
    return {
        "contour": contour,
        "ratio": max(side_a, side_b) / max(1.0, min(side_a, side_b)),
        "symmetry": symmetry,
        "area_frac": float(cv2.contourArea(contour)) / max(1, width * height),
        "endpoints": endpoints,
        "branches": branches,
    }


def shape_match_score(reference_photo: bytes | None, candidate: bytes | None) -> float:
    """候选图与原图的结构差异分：0 最像，越大越不像；无法计算时返回 0。"""
    if not reference_photo or not candidate:
        return 0.0
    try:
        import cv2  # noqa: PLC0415
        import math as _math
    except Exception:  # noqa: BLE001
        return 0.0
    reference = _shape_signature(reference_photo)
    shape = _shape_signature(candidate)
    if not reference or not shape:
        return 0.0
    ratio_cost = abs(_math.log(max(shape["ratio"], 0.01) / max(reference["ratio"], 0.01)))
    symmetry_cost = max(0.0, reference["symmetry"] - shape["symmetry"])
    hu_cost = cv2.matchShapes(
        reference["contour"], shape["contour"], cv2.CONTOURS_MATCH_I2, 0.0
    )
    # 骨架端点/分支点差异：直接对应「把手数量」——多一根手柄会让端点数 +2、分支点 +1。
    # 权重低于轮廓项：场景图分割噪声会带来 1-2 个伪端点，不能让它一票否决。
    count_cost = (
        abs(shape["endpoints"] - reference["endpoints"]) * 0.10
        + abs(shape["branches"] - reference["branches"]) * 0.08
    )
    return (
        ratio_cost * 1.2
        + symmetry_cost * 2.0
        + min(float(hu_cost), 2.0) * 0.5
        + count_cost
    )


def _text_safety_cost(candidate: bytes | None) -> float:
    """候选图顶部 28% 的边缘能量（0~1）：越低越空，标题越好放、越不容易压主体。"""
    if not candidate:
        return 0.0
    try:
        image = Image.open(BytesIO(candidate)).convert("L")
    except (OSError, ValueError):
        return 0.0
    width, height = image.size
    band = image.crop((0, 0, width, max(1, int(height * 0.28)))).resize((48, 16))
    values = list(band.filter(ImageFilter.FIND_EDGES).getdata())
    return sum(values) / max(1, len(values)) / 255.0


def pick_best_main(
    reference_photo: bytes | None, candidates: Sequence[bytes | None]
) -> bytes | None:
    """多张主图候选里挑结构最接近原图、且顶部留白更好放标题的一张。"""
    available = [item for item in candidates if item]
    if len(available) <= 1:
        return available[0] if available else None
    scored = [
        (shape_match_score(reference_photo, item) + _text_safety_cost(item) * 1.2, item)
        for item in available
    ]
    scored.sort(key=lambda pair: pair[0])
    return scored[0][1]


def compose_long(
    plan: DesignPlan,
    panels: Sequence[bytes],
    *,
    width: int = 1200,
    gap: int = 26,
) -> bytes:
    """把 panels（已出图字节）竖排拼成「拼接详情图」；空输入返回空字节。"""
    tiles: list[Image.Image] = []
    for panel in panels:
        if not panel:
            continue
        try:
            image = Image.open(BytesIO(panel)).convert("RGB")
        except (OSError, ValueError):
            continue
        if image.width != width:
            height = max(1, int(image.height * width / max(1, image.width)))
            image = image.resize((width, height), Image.LANCZOS)
        tiles.append(image)
    if not tiles:
        return b""

    header_h = int(width * 0.115)
    total_h = header_h + sum(t.height for t in tiles) + gap * (len(tiles) + 1)
    canvas = Image.new("RGB", (width, total_h), (250, 249, 247))
    draw = ImageDraw.Draw(canvas)

    accent = plan.visual_style.accent
    draw.rectangle([0, 0, width, max(6, int(width * 0.008))], fill=accent)

    margin = int(width * 0.055)
    headline = str(plan.copy.get("headline", "")).strip() or plan.suite.label
    lines, font = _fit(
        draw,
        headline,
        path=plan.fonts.get("title", ""),
        base_size=int(width * 0.048),
        min_size=int(width * 0.026),
        max_width=width - margin * 2,
        max_lines=1,
    )
    draw.text((margin, int(header_h * 0.26)), lines[0], font=font, fill=(24, 26, 31))

    eyebrow_font = _font(max(12, int(width * 0.018)), plan.fonts.get("subtitle", ""))
    draw.text(
        (margin, int(header_h * 0.70)),
        scene_caption(plan.suite.key),
        font=eyebrow_font,
        fill=accent,
    )

    y = header_h + gap
    for index, tile in enumerate(tiles):
        canvas.paste(tile, (0, y))
        y += tile.height
        if index < len(tiles) - 1:
            draw.line(
                [(margin, y + gap // 2), (width - margin, y + gap // 2)],
                fill=(226, 224, 220),
                width=2,
            )
        y += gap

    buffer = BytesIO()
    canvas.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()