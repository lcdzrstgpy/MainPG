"""规格原图「避让中文裁剪 + 同链接统一缩放」的单元测试。

覆盖三件事：
1. 几何：最大无文字正方形能避开底部/角落中文，且不会裁到太小；
2. 规范化：带中文框时裁掉文字，整条链接同一参考短边时只缩不放、输出一致；
3. 边界：中文铺满全图时放弃裁剪，仍输出 800×800 方图（回退白底补方）。
"""
from __future__ import annotations

import io

import pytest
from PIL import Image

from wh_local.modules.product_processing.domain.sku_image_crop import (
    crop_scale_reference,
    find_text_free_square,
    inflate_boxes,
)
from wh_local.modules.product_processing.preview_image_service import (
    _normalize_sku_image_800,
    _parse_sku_text_boxes,
)


def _jpeg(width: int, height: int, *, band: int = 0) -> bytes:
    """生成测试图：白底 + 一块居中深蓝「商品」矩形，``band`` 控制商品高度。

    商品块只占上部，底部留白用来放置中文框：裁剪后蓝色像素占比可用来验证
    「商品被裁小 / 被缩小」，也能确认裁掉的确实是文字带而不是商品主体。
    """
    image = Image.new("RGB", (width, height), (255, 255, 255))
    if band:
        top = max(0, (height - band) // 3)
        for y in range(top, min(height, top + band)):
            for x in range(max(0, width // 4), min(width, width * 3 // 4)):
                image.putpixel((x, y), (20, 60, 200))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def _size(content: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(content)) as image:
        return image.size


def test_find_text_free_square_avoids_bottom_text_band() -> None:
    """底部整条中文带：正方形必须整体落在带子之上。"""
    width, height = 750, 1000
    boxes = [(0, 900, 750, 960)]

    square = find_text_free_square(width, height, boxes)

    assert square is not None
    x0, y0, x1, y1 = square
    assert x1 - x0 == y1 - y0
    # 膨胀后的框上边界在 900 之上，正方形底边必须不越过它。
    assert y1 <= 900
    assert 0 <= x0 and x1 <= width


def test_find_text_free_square_between_top_and_bottom_bands_is_centered() -> None:
    """上下各一条中文带（真实 800×800 规格图）：仍要裁出可用正方形，且居中不贴左。

    实测草稿 1000000000569 的框就是这个形状。此前的落位只试「贴顶 / 居中 / 贴底」，
    可用高度约 497 而候选只有 0 / 151 / 303，全部会压到其中一条带子，于是整张图
    放弃裁剪；修好后同时要求横向居中，避免把右侧主体切掉。
    """
    boxes = [
        (29, 53, 278, 98), (381, 59, 562, 95), (579, 62, 762, 90),
        (148, 612, 284, 637), (498, 612, 659, 637),
    ]

    square = find_text_free_square(800, 800, boxes)

    assert square is not None
    x0, y0, x1, y1 = square
    assert x1 - x0 == y1 - y0
    # 上带下沿约 109、下带上沿约 606：正方形整体落在两条带子之间。
    assert y0 >= 109 and y1 <= 606
    assert 480 <= x1 - x0 <= 500
    # 居中落位（左右各留白），而不是贴左的 x0=0。
    assert x0 >= 100 and x1 <= 700


def test_find_text_free_square_prefers_uniform_ladder_size() -> None:
    """边长取短边整分位：750 宽 / 1000 高，无遮挡时优先 750 或 500，不会出现零散尺寸。"""
    square = find_text_free_square(750, 1000, [(700, 950, 740, 990)])

    assert square is not None
    side = square[2] - square[0]
    assert side in {750, 500, 333, 250}


def test_find_text_free_square_gives_up_when_text_covers_image() -> None:
    """中文铺满全图时放弃裁剪（返回 None），由调用方回退白底补方。"""
    boxes = [(0, 0, 800, 1000)]

    assert find_text_free_square(800, 1000, boxes) is None


def test_find_text_free_square_rejects_wide_text_only_image() -> None:
    """文字条过宽导致只能裁出很窄的竖条时放弃：超过 min_keep_ratio 才采用。"""
    # 左右各一条竖直中文，中间只剩 100px 宽，远低于短边 800 的 55%。
    boxes = [(0, 0, 350, 800), (450, 0, 800, 800)]

    assert find_text_free_square(800, 800, boxes) is None


def test_inflate_boxes_pads_each_box() -> None:
    """框按自身宽高外扩，避免把贴边半截字留在图上。"""
    inflated = inflate_boxes([(100, 200, 200, 240)])

    assert len(inflated) == 1
    x0, y0, x1, y1 = inflated[0]
    assert x0 < 100 and y0 < 200 and x1 > 200 and y1 > 240


def _blue_ratio(content: bytes) -> float:
    """商品（蓝色）像素占全图比例：用来验证「同链接统一比例」后各变种视觉一致。"""
    with Image.open(io.BytesIO(content)) as image:
        pixels = list(image.convert("RGB").getdata())
    if not pixels:
        return 0.0
    blue = sum(1 for pixel in pixels if pixel[2] > 150 and pixel[0] < 90)
    return blue / len(pixels)


def test_normalize_crops_out_chinese_bottom_band() -> None:
    """带中文框：裁掉底部文字带后仍是 800×800 方图。"""
    content = _jpeg(600, 900, band=850)

    normalized = _normalize_sku_image_800(
        content, text_boxes=[(0, 820, 600, 880)]
    )

    assert normalized is not None
    assert _size(normalized) == (800, 800)


def test_normalize_skips_already_valid_square_without_boxes() -> None:
    """已合格的 1:1 大图、无中文框、且未要求统一尺度：不重编码（沿用原图 URL 省成本）。"""
    assert _normalize_sku_image_800(_jpeg(900, 900, band=400)) is None


def test_normalize_applies_shared_scale_reference() -> None:
    """同链接统一缩放：整条链接用同一参考短边时，各变种都不被放大且输出同为 800×800。

    说明：裁剪只发生在有中文的变种上，因此不同变种的商品「占画面比例」不可能完全相等
    （裁掉文字带等于把商品放大了一点）。这里保证的是工程上可实现的统一：同一参考尺度、
    只缩不放、输出尺寸一致，避免一条链接里变种尺寸参差不齐。
    """
    boxes = [(0, 820, 600, 880)]
    tall = _jpeg(600, 900, band=450)
    wide = _jpeg(900, 900, band=450)

    scaled_tall = _normalize_sku_image_800(tall, text_boxes=boxes, reference_short_side=600)
    scaled_wide = _normalize_sku_image_800(wide, reference_short_side=600)

    assert scaled_tall is not None and scaled_wide is not None
    assert _size(scaled_tall) == _size(scaled_wide) == (800, 800)
    # 900 方图本身已合格（不传参考时会返回 None 沿用原图）；给了参考短边 600 就必须真的
    # 缩小——把 900×900 整图缩到 600 再放大，商品像素占比应低于原图。
    assert _normalize_sku_image_800(wide) is None
    assert _blue_ratio(scaled_wide) < 0.25


def test_parse_sku_text_boxes_roundtrip() -> None:
    """落库的中文框公式能原样解析回来，脏数据被忽略。"""
    assert _parse_sku_text_boxes("0,820,600,880|10,20,30,40") == [
        (0, 820, 600, 880),
        (10, 20, 30, 40),
    ]
    assert _parse_sku_text_boxes("") == []
    assert _parse_sku_text_boxes("bad|1,2,3") == []
    assert _parse_sku_text_boxes("5,5,5,5") == []


def test_find_text_free_square_square_image_with_bottom_band() -> None:
    """真实场景：1000×1000 方图、中文带贴底占约 20%，必须裁出接近满幅的正方形。

    回归保护：整分位档位（1000/900/500/333）在这个尺寸上一个都用不上——1000 会压到
    文字带、900 又超过可用高度（约 800），此前会直接返回 None 从而完全放弃裁剪。
    """
    boxes = [(46, 810, 259, 896), (29, 908, 716, 970)]

    square = find_text_free_square(1000, 1000, boxes)

    assert square is not None
    x0, y0, x1, y1 = square
    side = x1 - x0
    assert side == y1 - y0
    # 可用高度受文字带上边界（约 782）限制，但不应比它小太多。
    assert 700 <= side <= 800
    assert y1 <= 810


def test_find_text_free_square_keeps_minimum_ratio_guard() -> None:
    """补出来的边长同样受 min_keep_ratio 保护：中文占掉过多画面时仍然放弃。"""
    # 上下一共压掉一半高度，剩余可用边长低于短边 55%。
    boxes = [(0, 0, 900, 300), (0, 700, 900, 1000)]

    assert find_text_free_square(900, 1000, boxes) is None


def test_crop_scale_reference_is_ratio() -> None:
    assert crop_scale_reference(750, 500) == pytest.approx(2 / 3)
    assert crop_scale_reference(0, 500) == 0.0
