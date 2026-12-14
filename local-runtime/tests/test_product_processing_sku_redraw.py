"""SKU 规格图「AI 重绘」的分组与执行器单元测试。

覆盖用户 2026-12-14 拍板的口径：
1. 只重绘检测不通过的变种（调用方按 ``RedrawLink`` 传进来）；
2. 单张 → 单独整图，2~4 张 → 与其它链接拼四宫格；
3. 不足 4 格用补格图凑满，凑不齐就不重绘（回退裁剪）；
4. 生图/校验失败落失败标记且不再重复付费；成功结果落盘复用。
"""
from __future__ import annotations

import io
import hashlib
from types import SimpleNamespace

from PIL import Image, ImageColor

from wh_local.modules.product_processing.domain import sku_redraw
from wh_local.modules.product_processing.sku_redraw_service import SkuRedrawService


def _slot(draft_id: int, key: str, url: str) -> sku_redraw.RedrawSlot:
    return sku_redraw.RedrawSlot(draft_id=draft_id, variant_key=key, image_url=url)


def _link(draft_id: int, slots: list[sku_redraw.RedrawSlot], fillers: tuple[str, ...] = ()) -> sku_redraw.RedrawLink:
    return sku_redraw.RedrawLink(
        draft_id=draft_id, slots=tuple(slots), filler_images=fillers,
    )


def test_single_slot_link_uses_whole_image_group() -> None:
    """只有 1 张不合格：单张整图重绘，不拼四宫格。"""
    groups = sku_redraw.build_groups(
        [_link(1, [_slot(1, "A", "https://cdn/a.jpg")])], max_groups=20,
    )

    assert len(groups) == 1
    assert groups[0].kind == sku_redraw.KIND_SINGLE
    assert [cell.image_url for cell in groups[0].cells] == ["https://cdn/a.jpg"]


def test_two_links_pair_into_one_four_grid() -> None:
    """两条链接各 2 张不合格：跨链接拼成一格四宫格。"""
    links = [
        _link(1, [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg")]),
        _link(2, [_slot(2, "C", "https://cdn/c.jpg"), _slot(2, "D", "https://cdn/d.jpg")]),
    ]

    groups = sku_redraw.build_groups(links, max_groups=20)

    assert len(groups) == 1
    assert groups[0].kind == sku_redraw.KIND_GRID
    assert [cell.image_url for cell in groups[0].cells] == [
        "https://cdn/a.jpg", "https://cdn/b.jpg", "https://cdn/c.jpg", "https://cdn/d.jpg",
    ]
    assert groups[0].kind == sku_redraw.KIND_GRID


def test_leftover_slots_are_padded_with_main_image() -> None:
    """3 张不合格：用主图补第 4 格，补格不带槽位（出图后丢弃）。"""
    groups = sku_redraw.build_groups(
        [
            _link(
                1,
                [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg"),
                 _slot(1, "C", "https://cdn/c.jpg")],
                fillers=("https://cdn/main.jpg",),
            )
        ],
        max_groups=20,
    )

    assert len(groups) == 1
    cells = groups[0].cells
    assert len(cells) == 4
    assert cells[3].slot is None
    assert cells[3].image_url == "https://cdn/main.jpg"


def test_leftover_without_filler_is_skipped() -> None:
    """拼不满又没有补格图：这一组不重绘（回退裁剪），不浪费一次生图。"""
    groups = sku_redraw.build_groups(
        [_link(1, [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg")])],
        max_groups=20,
    )

    assert groups == []


def test_shared_image_counts_once_and_variants_beyond_cap_are_dropped() -> None:
    """同图多变种只算 1 张；一条链接超过 4 张的部分不再重绘。"""
    slots = [
        _slot(1, "A1", "https://cdn/a.jpg"),
        _slot(1, "A2", "https://cdn/a.jpg"),
        _slot(1, "B", "https://cdn/b.jpg"),
        _slot(1, "C", "https://cdn/c.jpg"),
        _slot(1, "D", "https://cdn/d.jpg"),
        _slot(1, "E", "https://cdn/e.jpg"),
    ]

    groups = sku_redraw.build_groups([_link(1, slots)], max_groups=20)

    urls = [cell.image_url for cell in groups[0].cells]
    assert len(urls) == 4
    assert "https://cdn/e.jpg" not in urls
    assert len(set(urls)) == 4


def test_group_limit_caps_generation() -> None:
    """成本闸门：组数超过上限时只保留前 N 组。"""
    links = [
        _link(index, [_slot(index, f"K{index}", f"https://cdn/{index}.jpg")])
        for index in range(1, 4)
    ]

    groups = sku_redraw.build_groups(links, max_groups=2)

    assert len(groups) == 2


def _grid_bytes(colors: tuple[str, str, str, str], *, size: int = 2048) -> bytes:
    """生成一张 2×2 的四宫格母图，每格一个纯色块（便于校验拆分与去重）。"""
    image = Image.new("RGB", (size, size), "white")
    half = size // 2
    boxes = ((0, 0), (half, 0), (0, half), (half, half))
    for (left, top), color in zip(boxes, colors):
        for x in range(left + 8, left + half - 8, 4):
            for y in range(top + 8, top + half - 8, 4):
                for dx in range(4):
                    for dy in range(4):
                        image.putpixel((x + dx, y + dy), ImageColor.getrgb(color))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeMedia:
    """假生图器：固定返回一张四色四宫格，可注入校验失败场景。"""

    def __init__(self, grid: bytes | None = None) -> None:
        self.calls = 0
        self._grid = grid

    def generate(self, **kwargs: object) -> SimpleNamespace:
        self.calls += 1
        content = self._grid or _grid_bytes(("red", "green", "blue", "yellow"))
        return SimpleNamespace(content=content)

    def split_premium_four_grid(self, media: SimpleNamespace) -> list[SimpleNamespace]:
        with Image.open(io.BytesIO(media.content)) as opened:
            image = opened.convert("RGB")
        width, height = image.size
        half_x, half_y = width // 2, height // 2
        boxes = (
            (0, 0, half_x, half_y),
            (half_x, 0, width, half_y),
            (0, half_y, half_x, height),
            (half_x, half_y, width, height),
        )
        panels: list[SimpleNamespace] = []
        for box in boxes:
            buffer = io.BytesIO()
            image.crop(box).save(buffer, format="PNG")
            panels.append(SimpleNamespace(content=buffer.getvalue()))
        panels.append(SimpleNamespace(content=media.content))  # 汇总图，调用方会丢弃
        return panels

    def split_four_grid(self, media: SimpleNamespace, **kwargs: object) -> list[SimpleNamespace]:
        return self.split_premium_four_grid(media)[:4]


def _service(tmp_path, media: _FakeMedia, *, inspector=None, max_groups: int = 20) -> tuple[SkuRedrawService, list[bytes]]:
    published: list[bytes] = []

    def _publish(content: bytes, content_type: str, workspace_id: str) -> str:
        published.append(content)
        # 生产侧的发布回执表按内容 digest 去重，这里同样用内容哈希当 URL，验证「同图复用」。
        return f"https://cos.example/{hashlib.sha256(content).hexdigest()[:12]}.jpg"

    service = SkuRedrawService(
        cache_root=tmp_path,
        media_provider=lambda: media,
        publisher=_publish,
        inspector=inspector,
        max_groups_per_task=max_groups,
        max_workers=1,
    )
    return service, published


def _grid_link() -> sku_redraw.RedrawLink:
    return _link(
        1,
        [
            _slot(1, "A", "https://cdn/a.jpg"),
            _slot(1, "B", "https://cdn/b.jpg"),
            _slot(1, "C", "https://cdn/c.jpg"),
            _slot(1, "D", "https://cdn/d.jpg"),
        ],
    )


def test_redraw_publishes_four_800_panels_and_reuses_cache(tmp_path) -> None:
    media = _FakeMedia()
    service, published = _service(tmp_path, media)

    first = service.redraw([_grid_link()], workspace_id="local", budget_key="t1")
    second = service.redraw([_grid_link()], workspace_id="local", budget_key="t1")

    assert len(first) == 4
    assert first == second
    # 第二次全部命中磁盘缓存，不再调用生图（不重复付费）。
    assert media.calls == 1
    assert len(published) == 8  # 两次各发布 4 张（发布回执表去重在 service 之外）
    with Image.open(io.BytesIO(published[0])) as image:
        assert image.size == (800, 800)


def test_repeated_panels_are_rejected_and_cached_as_failure(tmp_path) -> None:
    """四格重复 = 结构性坏图：判失败、回退裁剪，并落失败标记避免反复撞。"""
    media = _FakeMedia(grid=_grid_bytes(("red", "red", "red", "red")))
    service, published = _service(tmp_path, media)

    assert service.redraw([_grid_link()], workspace_id="local", budget_key="t1") == {}
    assert published == []
    # 失败标记生效：第二次连生图都不调。
    assert service.redraw([_grid_link()], workspace_id="local", budget_key="t1") == {}
    assert media.calls == 1


def test_text_detected_panel_rejects_group(tmp_path) -> None:
    """成品里检出文字（中文或显著英文字）→ 整组回退裁剪。"""
    media = _FakeMedia()
    service, published = _service(tmp_path, media, inspector=lambda _content: {"has_chinese": True})

    assert service.redraw([_grid_link()], workspace_id="local", budget_key="t1") == {}
    assert published == []


def test_redraw_targets_only_include_detected_defects() -> None:
    """只有检测判不通过的变种才进重绘名单；判定干净的原图一律不动。"""
    import json

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    state = {
        "judged": True,
        "needs_normalize_variant_keys": ["A"],
        "text_box_variant_keys": ["B"],
        "uncropable_variant_keys": ["C"],
    }
    draft = {
        "sku_availability_raw": json.dumps(
            {"chinese_variant_keys": ["D"], "all_sku_chinese": True}
        )
    }

    targets = PreviewImageService._sku_redraw_targets(service, draft, state)

    assert targets == {"A", "B", "C", "D"}
    # 未判定（从没检测过）：不知道哪几张不合格，不重绘，维持原有回退主图行为。
    assert PreviewImageService._sku_redraw_targets(service, draft, {"judged": False}) == set()


def test_budget_limits_generation_per_task(tmp_path) -> None:
    """成本闸门：同一任务最多 1 组时，第二条链接不再生图。"""
    media = _FakeMedia()
    service, _published = _service(tmp_path, media, max_groups=1)
    links = [
        _grid_link(),
        _link(
            2,
            [
                _slot(2, "E", "https://cdn/e.jpg"),
                _slot(2, "F", "https://cdn/f.jpg"),
                _slot(2, "G", "https://cdn/g.jpg"),
                _slot(2, "H", "https://cdn/h.jpg"),
            ],
        ),
    ]

    result = service.redraw(links, workspace_id="local", budget_key="t1")

    assert len(result) == 4
    assert media.calls == 1
