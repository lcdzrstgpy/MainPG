"""细节图左栏小图改用轮播最后 3 张 AI 图 + 视觉描述（2026-12-15 口径）。

覆盖：
- ``compose_detail(inserts=..., labels=..., notes=...)`` 用传入小图替换左栏裁切；
- ``_recompose_design_detail_with_scenes`` 从轮播尾部倒取最多 3 张（跳过细节图自身）、
  原位替换细节图并同步 path_by_shot；视觉描述缺失时回退 plan 原文案但图仍替换。
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from wh_local.modules.product_processing.domain.design_compositor import compose_detail
from wh_local.modules.product_processing.domain.design_director import (
    DesignPlan,
    Suite,
    VisualStyle,
)
from wh_local.modules.product_processing.service import ProductProcessingService


def _jpeg(color: tuple[int, int, int], size: tuple[int, int] = (400, 400)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def _product_photo() -> bytes:
    image = Image.new("RGB", (900, 900), (250, 250, 250))
    for x in range(250, 650):
        for y in range(250, 650):
            image.putpixel((x, y), (30, 90, 200))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def _plan() -> DesignPlan:
    style = VisualStyle("简约棚拍", "极简洁净", ("low",), (), "geometric", (24, 26, 30))
    return DesignPlan(
        suite=Suite("test", "测试", "简约棚拍", "hands", ("a", "b", "c"), "scene", "long"),
        category_key="general",
        visual_style=style,
        color_hint="",
        font_family="geometric",
        fonts={},
        background_ref=None,
        component_refs={},
        copy={"headline": "Blue Item"},
        product_anchor={},
        detail_points=("a", "b", "c"),
        shot_specs=(),
        usage_mode="",
        style_brief="",
        detail_labels=("Alpha", "Beta", "Gamma"),
        detail_notes=("First plan note.", "Second plan note.", "Third plan note."),
    )


def _count_channel_dominant(content: bytes, index: int) -> int:
    image = Image.open(BytesIO(content)).convert("RGB")
    count = 0
    for r, g, b in image.getdata():
        if index == 0 and r > 150 and g < 90 and b < 90:
            count += 1
        elif index == 1 and g > 120 and r < 90 and b < 90:
            count += 1
        elif index == 2 and b > 120 and r < 90 and g < 90:
            count += 1
    return count


def test_compose_detail_uses_inserts_for_left_column():
    plan = _plan()
    photo = _product_photo()
    baseline = compose_detail(plan, photo)
    assert baseline[:2] == b"\xff\xd8"
    red, green, blue = _jpeg((220, 30, 30)), _jpeg((30, 170, 40)), _jpeg((30, 50, 220))
    content = compose_detail(
        plan,
        photo,
        inserts=[red, green, blue],
        labels=["Red Block", "Green Block", "Blue Block"],
        notes=["A red square.", "A green square.", "A blue square."],
    )
    assert content[:2] == b"\xff\xd8"
    assert content != baseline
    assert _count_channel_dominant(content, 0) > 500
    assert _count_channel_dominant(content, 1) > 500
    assert _count_channel_dominant(content, 2) > 500


def test_recompose_detail_takes_last_three_scene_images(tmp_path: Path):
    plan = _plan()
    photo = _product_photo()
    main_path = tmp_path / "main.jpg"
    thumb_a = tmp_path / "a.jpg"
    thumb_b = tmp_path / "b.jpg"
    detail = tmp_path / "detail.jpg"
    thumb_c = tmp_path / "c.jpg"
    main_path.write_bytes(photo)
    thumb_a.write_bytes(_jpeg((220, 30, 30)))
    thumb_b.write_bytes(_jpeg((30, 170, 40)))
    thumb_c.write_bytes(_jpeg((30, 50, 220)))
    detail.write_bytes(_jpeg((100, 100, 100)))
    new_path = str(tmp_path / "detail-scenes.jpg")

    seen: list[int] = []

    def describe(images, *, ai_notes=None):
        seen.append(len(images))
        return [("Handheld Size", "Fits in one hand."), ("Home Scene", "On a desk."), ("Gift Ready", "A blue box.")][: len(images)]

    fake_self = SimpleNamespace(
        _describe_thumb_images=describe,
        _design_path_bytes=lambda value, workspace_id: Path(value).read_bytes(),
        _persist_media_for_preview=lambda parts, task_id, draft_id, workspace_id: [new_path],
    )
    paths = [
        str(main_path),
        str(thumb_a),
        str(thumb_b),
        str(detail),
        str(thumb_c),
    ]
    regen = {"path_by_shot": {"detail": str(detail)}}
    notes: list[str] = []
    context = {"plan": plan, "photo": photo, "grade": "clean"}

    ProductProcessingService._recompose_design_detail_with_scenes(
        fake_self,
        paths,
        detail_path=str(detail),
        context=context,
        task_id=1,
        draft_id=2,
        workspace_id="ws",
        regen_out=regen,
        ai_notes=notes,
    )

    assert seen == [3]
    assert paths[3] == new_path
    assert regen["path_by_shot"]["detail"] == new_path
    assert any(note.startswith("designer:detail-scene-recomposed:3") for note in notes)


def test_recompose_detail_keeps_images_when_description_empty(tmp_path: Path):
    plan = _plan()
    photo = _product_photo()
    thumbs = []
    for index, color in enumerate(((220, 30, 30), (30, 170, 40), (30, 50, 220))):
        path = tmp_path / f"t{index}.jpg"
        path.write_bytes(_jpeg(color))
        thumbs.append(path)
    detail = tmp_path / "detail.jpg"
    detail.write_bytes(_jpeg((100, 100, 100)))
    new_path = str(tmp_path / "detail-fallback.jpg")
    fake_self = SimpleNamespace(
        _describe_thumb_images=lambda images, *, ai_notes=None: [],
        _design_path_bytes=lambda value, workspace_id: Path(value).read_bytes(),
        _persist_media_for_preview=lambda parts, task_id, draft_id, workspace_id: [new_path],
    )
    paths = [str(thumbs[0]), str(thumbs[1]), str(thumbs[2]), str(detail)]
    notes: list[str] = []
    ProductProcessingService._recompose_design_detail_with_scenes(
        fake_self,
        paths,
        detail_path=str(detail),
        context={"plan": plan, "photo": photo, "grade": "clean"},
        task_id=1,
        draft_id=2,
        workspace_id="ws",
        regen_out={},
        ai_notes=notes,
    )
    assert paths[3] == new_path
