"""原尺寸图本地重排：保持版面，只把尺寸数字换成英尺/英寸。

流程（确定性，不调用任何生图模型）：
    识别尺寸图 → 裁内容 → 归一化到 2048 白底 → OCR 全量文字框
    → 解析「数字+单位」并换算 → inpaint 擦除原文 → 按原框原位重绘英文
    → 校验输出无中文、至少改出一个值，否则放弃。

硬约束：成品只允许拉丁字符。原图中文擦不净、文字印在商品上、竖长图字太小，
一律返回 ``None``，由调用方回退「不加这张图」，绝不输出带中文的半成品。
"""

from __future__ import annotations

import io
import re

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .design_fonts import resolve_fonts
from .dimension_source_reuse import is_dimension_image

_CANVAS = 2048
_MIN_FONT = 20
_MIN_VALUE_BOX_HEIGHT = 20
_MAX_ERASE_RATIO = 0.30
_FT_THRESHOLD_IN = 24.0

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_NUM = r"\d+(?:\.\d+)?"
_LATIN_UNITS = r"(?:inches|inch|mm|cm|feet|foot|ft|in|m)\b"
_CN_UNITS = r"(?:厘米|毫米|米|英寸|英尺)"
_DIM_RE = re.compile(
    rf"(?P<nums>{_NUM}(?:\s*[x×*]\s*{_NUM})*)\s*(?P<unit>{_LATIN_UNITS}|{_CN_UNITS})",
    re.I,
)

# 1 单位 = 多少英寸
_UNIT_FACTOR: dict[str, float] = {
    "mm": 1 / 25.4,
    "毫米": 1 / 25.4,
    "cm": 1 / 2.54,
    "厘米": 1 / 2.54,
    "m": 100 / 2.54,
    "米": 100 / 2.54,
    "in": 1.0,
    "inch": 1.0,
    "inches": 1.0,
    "英寸": 1.0,
    "ft": 12.0,
    "foot": 12.0,
    "feet": 12.0,
    "英尺": 12.0,
}

# 中文标签 → 英文缩写；未命中的中文只擦不画。
_LABEL_MAP: dict[str, str] = {
    "产品信息": "PRODUCT INFO",
    "展开尺寸": "OPEN SIZE",
    "折叠尺寸": "FOLDED SIZE",
    "如下图所示": "AS SHOWN BELOW",
    "手办收纳盒": "FIGURE CASE",
    "收纳盒": "STORAGE BOX",
    "长度": "LENGTH",
    "宽度": "WIDTH",
    "高度": "HEIGHT",
    "深度": "DEPTH",
    "直径": "DIA",
    "内径": "INNER DIA",
    "外径": "OUTER DIA",
    "厚度": "THICKNESS",
    "承重": "LOAD",
    "重量": "WEIGHT",
    "颜色": "COLOR",
    "材质": "MATERIAL",
    "名称": "NAME",
    "尺寸": "SIZE",
    "规格": "SIZE",
    "展开": "OPEN",
    "折叠": "FOLDED",
    "透明": "CLEAR",
    "白色": "WHITE",
    "黑色": "BLACK",
    "红色": "RED",
    "蓝色": "BLUE",
    "绿色": "GREEN",
    "黄色": "YELLOW",
    "粉色": "PINK",
    "灰色": "GRAY",
    "塑料": "PLASTIC",
    "长": "L",
    "宽": "W",
    "高": "H",
    "深": "D",
    "厚": "T",
}
_LABEL_KEYS = sorted(_LABEL_MAP, key=len, reverse=True)


# ─────────────────────────────────────────────────────────────────────────────
# 单位换算
# ─────────────────────────────────────────────────────────────────────────────
def _format_inches(value: float, use_ft: bool) -> str:
    if value <= 0:
        return "0"
    if use_ft:
        total_half = round(value * 2) / 2
        feet = int(total_half // 12)
        rest = total_half - feet * 12
        if rest <= 0:
            return f"{feet}'"
        rest_text = f"{rest:.1f}".rstrip("0").rstrip(".")
        return f"{feet}' {rest_text}\""
    text = f"{round(value, 1):.1f}".rstrip("0").rstrip(".")
    return text or "0"


def _parse_dimensions(text: str) -> list[tuple[list[float], float, int, int]]:
    """返回 [(原始数值列表, 英寸换算系数, 起, 止)]；无单位数字不参与。"""
    matches: list[tuple[list[float], float, int, int]] = []
    for match in _DIM_RE.finditer(str(text or "")):
        unit = (match.group("unit") or "").strip().lower()
        factor = _UNIT_FACTOR.get(unit)
        if factor is None:
            continue
        numbers = [
            float(value)
            for value in re.split(r"\s*[x×*]\s*", match.group("nums"))
            if value
        ]
        if numbers:
            matches.append((numbers, factor, match.start(), match.end()))
    return matches


def _ascii_clean(text: str) -> str:
    return " ".join(re.sub(r"[^\x20-\x7e]", " ", str(text or "")).split())


def _convert_text(text: str) -> str:
    """把一个文本框里的尺寸数字换成英制；没有「数字+单位」返回空串。"""
    matches = _parse_dimensions(text)
    if not matches:
        return ""
    pieces: list[str] = []
    last = 0
    for numbers, factor, start, end in matches:
        inches = [number * factor for number in numbers]
        use_ft = max(inches) >= _FT_THRESHOLD_IN
        converted = " x ".join(_format_inches(value, use_ft) for value in inches)
        if not use_ft:
            converted += " in"
        pieces.append(str(text)[last:start])
        pieces.append(converted)
        last = end
    pieces.append(str(text)[last:])
    return _ascii_clean("".join(pieces))


def _label_english(text: str) -> str:
    compact = "".join(str(text or "").split())
    for key in _LABEL_KEYS:
        if key in compact:
            return _LABEL_MAP[key]
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# 图像处理
# ─────────────────────────────────────────────────────────────────────────────
def _content_crop(image: Image.Image) -> Image.Image:
    """裁掉纯色留白，让尺寸表尽量占满画布。"""
    width, height = image.size
    if width < 16 or height < 16:
        return image
    background = image.getpixel((2, 2))
    diff = ImageChops.difference(
        image, Image.new("RGB", image.size, background)
    ).convert("L")
    bbox = diff.point(lambda value: 255 if value > 18 else 0).getbbox()
    if bbox is None:
        return image
    pad_x = int((bbox[2] - bbox[0]) * 0.02)
    pad_y = int((bbox[3] - bbox[1]) * 0.02)
    return image.crop(
        (
            max(0, bbox[0] - pad_x),
            max(0, bbox[1] - pad_y),
            min(width, bbox[2] + pad_x),
            min(height, bbox[3] + pad_y),
        )
    )


def _contain(image: Image.Image, side: int) -> Image.Image:
    scale = min(side / max(1, image.width), side / max(1, image.height))
    sized = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
        Image.LANCZOS,
    )
    canvas = Image.new("RGB", (side, side), (255, 255, 255))
    canvas.paste(sized, ((side - sized.width) // 2, (side - sized.height) // 2))
    return canvas


def _load_font(path: str, size: int) -> ImageFont.ImageFont:
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    for candidate in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _median_color(pixels: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    if not pixels:
        return (0, 0, 0)
    reds = sorted(pixel[0] for pixel in pixels)
    greens = sorted(pixel[1] for pixel in pixels)
    blues = sorted(pixel[2] for pixel in pixels)
    middle = len(pixels) // 2
    return (reds[middle], greens[middle], blues[middle])


def _text_color(
    image: Image.Image, box: tuple[int, int, int, int]
) -> tuple[int, int, int]:
    """取框内与边框背景差异最大的文字颜色；分不清时按背景明暗选黑/白。"""
    x0, y0, x1, y1 = box
    region = image.crop((max(0, x0), max(0, y0), max(1, x1), max(1, y1)))
    width, height = region.size
    if width < 2 or height < 2:
        return (0, 0, 0)
    border: list[tuple[int, int, int]] = []
    for x in range(width):
        border.append(region.getpixel((x, 0)))
        border.append(region.getpixel((x, height - 1)))
    for y in range(height):
        border.append(region.getpixel((0, y)))
        border.append(region.getpixel((width - 1, y)))
    background = _median_color(border)

    def _distance(pixel: tuple[int, int, int]) -> int:
        return (
            abs(pixel[0] - background[0])
            + abs(pixel[1] - background[1])
            + abs(pixel[2] - background[2])
        )

    pixels = list(region.getdata())
    far = sorted(pixels, key=_distance, reverse=True)
    text_pixels = far[: max(5, len(far) // 20)]
    foreground = _median_color(text_pixels)
    if _distance(foreground) > 90:
        return foreground
    luminance = 0.299 * background[0] + 0.587 * background[1] + 0.114 * background[2]
    return (0, 0, 0) if luminance > 128 else (255, 255, 255)


def _inpaint(
    image: Image.Image, boxes: list[tuple[int, int, int, int]]
) -> Image.Image | None:
    if not boxes:
        return image
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - 没有 OpenCV 就放弃改版，不输出坏图
        return None
    array = np.array(image.convert("RGB"))
    height, width = array.shape[:2]
    mask = np.zeros((height, width), dtype=np.uint8)
    for x0, y0, x1, y1 in boxes:
        pad = max(3, int((y1 - y0) * 0.14))
        cv2.rectangle(
            mask,
            (max(0, x0 - pad), max(0, y0 - pad)),
            (min(width - 1, x1 + pad), min(height - 1, y1 + pad)),
            255,
            thickness=-1,
        )
    if int(mask.sum() / 255) > int(width * height * _MAX_ERASE_RATIO):
        return None
    repaired = cv2.inpaint(
        cv2.cvtColor(array, cv2.COLOR_RGB2BGR),
        mask,
        max(3, min(width, height) // 500),
        cv2.INPAINT_TELEA,
    )
    return Image.fromarray(cv2.cvtColor(repaired, cv2.COLOR_BGR2RGB))


def _draw_labels(
    image: Image.Image,
    ops: list[tuple[tuple[int, int, int, int], str, tuple[int, int, int]]],
) -> Image.Image:
    if not ops:
        return image
    fonts = resolve_fonts(style="tech")
    path = str(fonts.get("title") or fonts.get("subtitle") or "")
    draw = ImageDraw.Draw(image)
    for box, text, color in ops:
        x0, y0, x1, y1 = box
        target_height = max(1, y1 - y0)
        target_width = max(1, x1 - x0)
        size = max(_MIN_FONT, int(target_height * 0.86))
        font = _load_font(path, size)
        while size > _MIN_FONT:
            width = draw.textlength(text, font=font)
            if width <= target_width * 1.45:
                break
            size = max(_MIN_FONT, int(size * 0.92))
            font = _load_font(path, size)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]
        # 竖排文字（箱子侧面的高度标注）：框高远大于框宽时把文字旋转 90°，
        # 否则水平写会撑出框外、盖住商品。
        if target_height > target_width * 1.6:
            pad = 4
            layer = Image.new(
                "RGBA", (text_width + pad * 2, text_height + pad * 2), (0, 0, 0, 0)
            )
            ImageDraw.Draw(layer).text(
                (pad - bbox[0], pad - bbox[1]),
                text,
                font=font,
                fill=(color[0], color[1], color[2], 255),
            )
            rotated = layer.rotate(90, expand=True)
            if (
                rotated.width <= target_height * 1.45
                and rotated.height <= target_width * 1.8
            ):
                image.paste(
                    rotated,
                    (
                        int((x0 + x1) / 2 - rotated.width / 2),
                        int((y0 + y1) / 2 - rotated.height / 2),
                    ),
                    rotated,
                )
                continue
        x = int((x0 + x1) / 2 - text_width / 2 - bbox[0])
        y = int((y0 + y1) / 2 - text_height / 2 - bbox[1])
        draw.text((x, y), text, font=font, fill=color)
    return image


# ─────────────────────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────────────────────
def rework_dimension_chart(content: bytes) -> tuple[bytes | None, str]:
    """把原尺寸图重排成英制版本；返回 ``(JPEG 字节 | None, 原因)``。"""
    if not content:
        return None, "empty"
    from ..infrastructure.ocr_gate import (  # noqa: PLC0415
        recognize_text,
        recognize_text_boxes,
    )

    try:
        source = Image.open(io.BytesIO(content)).convert("RGB")
    except Exception:  # noqa: BLE001
        return None, "decode-failed"
    # 先放大到画布再 OCR：详情图里的尺寸数字常只有 10px，原尺寸直接识别会漏。
    canvas = _contain(_content_crop(source), _CANVAS)
    probe = io.BytesIO()
    canvas.save(probe, format="PNG")
    try:
        boxes = recognize_text_boxes(probe.getvalue(), max_edge=_CANVAS)
    except Exception:  # noqa: BLE001 - OCR 失败直接放弃
        return None, "ocr-failed"
    if not boxes:
        return None, "no-boxes"
    if not is_dimension_image([text for text, _box, _score in boxes]):
        return None, "not-dimension"

    erase_boxes: list[tuple[int, int, int, int]] = []
    draw_ops: list[tuple[tuple[int, int, int, int], str, tuple[int, int, int]]] = []
    converted = 0
    too_small = False
    for text, box, score in boxes:
        if score < 0.45:
            continue
        x0, y0, x1, y1 = box
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        value_text = _convert_text(text)
        if value_text:
            if y1 - y0 < _MIN_VALUE_BOX_HEIGHT:
                too_small = True
                continue
            converted += 1
            erase_boxes.append(box)
            draw_ops.append((box, value_text, _text_color(canvas, box)))
            continue
        if _CJK_RE.search(text):
            erase_boxes.append(box)
            english = _label_english(text)
            if not english:
                # 混合串（如「PET+PP材质」）：保留其中的拉丁型号/材质，擦掉中文。
                english = _ascii_clean(text)
                if not _ASCII_LETTER_RE.search(english):
                    english = ""
            if english:
                draw_ops.append((box, english, _text_color(canvas, box)))
    if too_small:
        return None, "values-too-small"
    if converted == 0:
        return None, "no-values"

    erased = _inpaint(canvas, erase_boxes)
    if erased is None:
        return None, "erase-failed"
    result = _draw_labels(erased, draw_ops)

    buffer = io.BytesIO()
    result.save(buffer, format="JPEG", quality=92, optimize=True)
    payload = buffer.getvalue()

    remaining = recognize_text(payload)
    if remaining is None:
        return None, "validate-failed"
    if any(_CJK_RE.search(line) for line in remaining):
        return None, "chinese-left"
    return payload, f"ok:values={converted}"
