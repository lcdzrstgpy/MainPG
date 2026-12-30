"""SKU 规格图「AI 重绘」的分组与执行器单元测试。

覆盖用户 2026-12-14 拍板的口径：
1. 只重绘检测不通过的变种（调用方按 ``RedrawLink`` 传进来）；
2. 一律按 4 宫格出图：单张、2~3 张都拼 4 宫格，不足的格子留白（不放商品、不用主图补格）；
3. 每 4 张一组额外计费 2 积分（``summarize`` 供处理前提醒）；
4. 生图/校验失败落失败标记且不再重复付费；成功结果落盘复用，留白格不参与重复校验。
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


def _link(draft_id: int, slots: list[sku_redraw.RedrawSlot]) -> sku_redraw.RedrawLink:
    return sku_redraw.RedrawLink(draft_id=draft_id, slots=tuple(slots))


def test_single_slot_link_still_outputs_four_grid_with_blank_cells() -> None:
    """只有 1 张不合格：照样出 4 宫格，其余 3 格留白。"""
    groups = sku_redraw.build_groups(
        [_link(1, [_slot(1, "A", "https://cdn/a.jpg")])], max_groups=20,
    )

    assert len(groups) == 1
    cells = groups[0].cells
    assert len(cells) == sku_redraw.GRID_CELL_COUNT
    assert cells[0].image_url == "https://cdn/a.jpg"
    assert [cell.blank for cell in cells[1:]] == [True, True, True]
    assert [cell.image_url for cell in groups[0].filled_cells] == ["https://cdn/a.jpg"]


def test_two_links_pair_into_one_four_grid() -> None:
    """两条链接各 2 张不合格：跨链接拼成一格四宫格。"""
    links = [
        _link(1, [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg")]),
        _link(2, [_slot(2, "C", "https://cdn/c.jpg"), _slot(2, "D", "https://cdn/d.jpg")]),
    ]

    groups = sku_redraw.build_groups(links, max_groups=20)

    assert len(groups) == 1
    assert [cell.image_url for cell in groups[0].cells] == [
        "https://cdn/a.jpg", "https://cdn/b.jpg", "https://cdn/c.jpg", "https://cdn/d.jpg",
    ]
    assert groups[0].filled_cells == groups[0].cells


def test_leftover_slots_are_left_blank_instead_of_main_image() -> None:
    """3 张不合格：第 4 格留白，不再用商品主图补格。"""
    groups = sku_redraw.build_groups(
        [
            _link(
                1,
                [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg"),
                 _slot(1, "C", "https://cdn/c.jpg")],
            )
        ],
        max_groups=20,
    )

    assert len(groups) == 1
    cells = groups[0].cells
    assert len(cells) == 4
    assert cells[3].blank
    assert cells[3].slot is None
    assert len(groups[0].slots) == 3


def test_two_slots_also_pad_to_four_cells() -> None:
    """2 张不合格且没有可配对的链接：一样出 4 宫格，后两格留白。"""
    groups = sku_redraw.build_groups(
        [_link(1, [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg")])],
        max_groups=20,
    )

    assert len(groups) == 1
    assert [cell.blank for cell in groups[0].cells] == [False, False, True, True]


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
    assert urls == [
        "https://cdn/a.jpg", "https://cdn/b.jpg", "https://cdn/c.jpg", "https://cdn/d.jpg",
    ]


def test_group_limit_caps_generation() -> None:
    """成本闸门：组数超过上限时只保留前 N 组（12 张 → 3 组，上限 2）。"""
    links = [
        _link(index, [_slot(index, f"K{index}", f"https://cdn/{index}.jpg")])
        for index in range(1, 13)
    ]

    groups = sku_redraw.build_groups(links, max_groups=2)

    assert len(groups) == 2


def test_summarize_reports_sku_images_groups_and_credits() -> None:
    """处理前提醒用：5 张不合格 → 2 组（4+1）→ 额外 4 积分。"""
    links = [
        _link(1, [_slot(1, f"K{index}", f"https://cdn/a{index}.jpg") for index in range(1, 5)]),
        _link(2, [_slot(2, "B", "https://cdn/b.jpg")]),
    ]

    summary = sku_redraw.summarize(links)

    assert summary == {
        "sku_images": 5,
        "groups": 2,
        "credits": 2 * sku_redraw.CREDITS_PER_GROUP,
    }
    assert sku_redraw.CREDITS_PER_GROUP == 2


def test_single_link_more_than_four_skus_all_redrawn_in_groups_of_four() -> None:
    """2026-12-23 用户口径：单条链接超过 4 张也要全部重绘，按 4 个一组无限分组。

    9 个不合格 SKU → 3 组（4+4+1），全部进入分组、不再截断回退裁剪。
    """
    slots = [_slot(1, f"K{index}", f"https://cdn/s{index}.jpg") for index in range(1, 10)]

    summary = sku_redraw.summarize([_link(1, slots)])
    groups = sku_redraw.build_groups([_link(1, slots)], max_groups=20)

    assert summary["sku_images"] == 9
    assert summary["groups"] == 3
    assert summary["credits"] == 3 * sku_redraw.CREDITS_PER_GROUP
    assert len(groups) == 3
    # 所有 9 张都进了分组（不是只保留前 4 张）。
    covered = {cell.image_url for group in groups for cell in group.filled_cells}
    assert covered == {slot.image_url for slot in slots}


def test_grid_prompt_requires_blank_cells_for_unfilled_slots() -> None:
    """留白格必须写进提示词，否则模型会自行补满四格。"""
    prompt = sku_redraw.build_grid_prompt(2)

    assert "本次只有 2 件商品" in prompt
    assert "其余 2 格" in prompt
    assert "纯白空白" in prompt
    # 四格全满时不该再出现留白要求。
    assert "其余" not in sku_redraw.build_grid_prompt(4)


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
        self.prompts: list[str] = []
        self._grid = grid

    def generate(self, **kwargs: object) -> SimpleNamespace:
        self.calls += 1
        self.prompts.append(str(kwargs.get("prompt") or ""))
        content = self._grid or _grid_bytes(("red", "green", "blue", "yellow"))
        return SimpleNamespace(content=content)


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


def test_blank_cells_are_not_checked_against_duplicate_panels(tmp_path) -> None:
    """留白格天然是同样的纯白：只校验有商品的格子，不能被判成「四格重复」。"""
    media = _FakeMedia(grid=_grid_bytes(("red", "green", "white", "white")))
    service, published = _service(tmp_path, media)

    result = service.redraw(
        [_link(1, [_slot(1, "A", "https://cdn/a.jpg"), _slot(1, "B", "https://cdn/b.jpg")])],
        workspace_id="local",
        budget_key="t1",
    )

    assert sorted(result) == [(1, "A"), (1, "B")]
    assert len(published) == 2
    assert "本次只有 2 件商品" in media.prompts[0]


def test_cached_panels_for_draft_reads_ok_cache_only(tmp_path) -> None:
    """成品库/发布页只读缓存：按链接取已落盘重绘成品，不触发生图。"""
    media = _FakeMedia(grid=_grid_bytes(("red", "green", "white", "white")))
    service, _ = _service(tmp_path, media)
    links = [
        _link(7, [_slot(7, "A", "https://cdn/a.jpg"), _slot(7, "B", "https://cdn/b.jpg")]),
    ]
    assert service.redraw(links, workspace_id="local", budget_key="t1", publish=False) == {}
    assert media.calls == 1

    panels = service.cached_panels_for_draft(7)
    assert sorted(panels) == ["A", "B"]
    assert media.calls == 1
    assert service.cached_panels_for_draft(8) == {}


def test_cached_sku_redraw_urls_maps_shared_and_fallback_variants() -> None:
    from types import SimpleNamespace

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    class _Cache:
        def __init__(self, panels: dict[str, bytes]) -> None:
            self._panels = panels

        def cached_panels_for_draft(self, draft_id: int) -> dict[str, bytes]:
            assert draft_id in {7, 8}
            return dict(self._panels)

    def _resolver(panels: dict[str, bytes], *, draft: dict, records: list[dict]) -> dict[str, str]:
        fake = SimpleNamespace(
            sku_redraw=_Cache(panels),
            _sku_redraw_link_fallback=lambda _draft: "https://img/main.jpg",
            _publish_bytes_best_effort=lambda content, content_type, workspace_id: (
                "https://cos/redraw-a.jpg" if content == b"panel-a" else ""
            ),
        )
        return PreviewImageService.cached_sku_redraw_urls(fake, draft, records, "local")

    # 同图变种 B 复用 A 的成品；C 没有重绘成品、D 是人工覆盖，都不被重绘 URL 顶掉。
    draft = {
        "id": 7,
        "preview_overrides": {"variant_image_urls": {"D": "https://cos/manual-d.jpg"}},
    }
    records = [
        {"sku_id": "A", "image_url": "https://img/a.jpg"},
        {"sku_id": "B", "image_url": "https://img/a.jpg"},
        {"sku_id": "C", "image_url": "https://img/c.jpg"},
        {"sku_id": "D", "image_url": "https://img/d.jpg"},
    ]
    assert _resolver({"A": b"panel-a"}, draft=draft, records=records) == {
        "A": "https://cos/redraw-a.jpg",
        "B": "https://cos/redraw-a.jpg",
    }

    # 无 SKU 图链接：全部变种（记录里图片都为空）复用按主图重绘的那一张成品。
    empty_records = [
        {"sku_id": "5272363778398", "image_url": ""},
        {"sku_id": "5278114064025", "image_url": ""},
        {"sku_id": "6065380341916", "image_url": ""},
    ]
    assert _resolver(
        {"5272363778398": b"panel-a"},
        draft={"id": 8, "preview_overrides": {}},
        records=empty_records,
    ) == {
        "5272363778398": "https://cos/redraw-a.jpg",
        "5278114064025": "https://cos/redraw-a.jpg",
        "6065380341916": "https://cos/redraw-a.jpg",
    }

    # 严格原图 / 全部用主图：不覆盖。
    strict_draft = {"id": 7, "preview_overrides": {"strict_sku_source": True}}
    assert _resolver({"A": b"panel-a"}, draft=strict_draft, records=records) == {}
    main_draft = {"id": 7, "preview_overrides": {"variant_image_mode": "main"}}
    assert _resolver({"A": b"panel-a"}, draft=main_draft, records=records) == {}


def test_repeated_filled_panels_are_rejected_and_cached_as_failure(tmp_path) -> None:
    """有商品的格子重复 = 结构性坏图：判失败、回退裁剪，并落失败标记避免反复撞。"""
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


def test_link_without_sku_images_redraws_from_product_main_image() -> None:
    """来源没有 SKU 图（no_sku_image）：用商品主图当参考图，整条链接只出 1 张再复用。"""
    import json

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    draft = {
        "sku_availability_raw": json.dumps(
            {"reason": "no_sku_image", "sku_image_count": 0}
        ),
        "raw_payload": {"source_image_urls": ["https://cdn/main.jpg"]},
    }

    link = PreviewImageService._sku_redraw_link(
        service,
        draft_id=7,
        records=[
            {"sku_id": "A", "attributes": {"颜色": "来图定制"}, "image_url": None},
            {"sku_id": "B", "attributes": {"颜色": "来样定制"}, "image_url": None},
        ],
        sku_state={"judged": False},
        draft=draft,
        manual_keys=set(),
        fallback_image="https://cdn/main.jpg",
    )

    assert link is not None
    assert [slot.variant_key for slot in link.slots] == ["A", "B"]
    # 两个变种共用同一张主图：分组时去重成 1 张，其余 3 格留白。
    groups = sku_redraw.build_groups([link], max_groups=5)
    assert len(groups) == 1
    assert [cell.image_url for cell in groups[0].filled_cells] == ["https://cdn/main.jpg"]
    assert [cell.blank for cell in groups[0].cells] == [False, True, True, True]


def test_link_without_sku_images_and_without_main_image_is_skipped() -> None:
    """没有 SKU 图、也拿不到商品主图时没有参考图可用，不重绘。"""
    import json

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    draft = {"sku_availability_raw": json.dumps({"reason": "no_sku_image"})}

    assert PreviewImageService._sku_redraw_link(
        service,
        draft_id=7,
        records=[{"sku_id": "A", "attributes": {}, "image_url": None}],
        sku_state={"judged": False},
        draft=draft,
        manual_keys=set(),
        fallback_image="",
    ) is None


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


def test_ai_mode_redraws_every_variant_regardless_of_availability() -> None:
    """ai 模式：未判定（judged=False）也全部建槽位；缺图/不安全 URL 退到商品主图。"""
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    draft = {"sku_availability_raw": None, "preview_overrides": {"variant_image_mode": "ai"}}

    link = PreviewImageService._sku_redraw_link(
        service,
        draft_id=7,
        records=[
            {"sku_id": "A", "attributes": {"颜色": "红"}, "image_url": "https://cdn/a.jpg"},
            {"sku_id": "B", "attributes": {"颜色": "蓝"}, "image_url": None},
            {"sku_id": "C", "attributes": {"颜色": "绿"}, "image_url": "javascript:alert(1)"},
            {"sku_id": "D", "attributes": {"颜色": "黑"}, "image_url": "https://cdn/d.jpg"},
            {"sku_id": "E", "attributes": {"颜色": "白"}, "image_url": "https://cdn/e.jpg"},
        ],
        sku_state={"judged": False},
        draft=draft,
        manual_keys={"D"},
        excluded_keys={"E"},
        fallback_image="https://cdn/main.jpg",
        mode="ai",
    )

    assert link is not None
    assert [(slot.variant_key, slot.image_url) for slot in link.slots] == [
        ("A", "https://cdn/a.jpg"),
        ("B", "https://cdn/main.jpg"),
        ("C", "https://cdn/main.jpg"),
    ]
    # 共享主图的两个变种去重成 1 张，其余 3 格留白。
    groups = sku_redraw.build_groups([link], max_groups=5)
    assert len(groups) == 1
    assert [cell.image_url for cell in groups[0].filled_cells] == [
        "https://cdn/a.jpg",
        "https://cdn/main.jpg",
    ]
    assert [cell.blank for cell in groups[0].cells] == [False, False, True, True]


def test_ai_mode_respects_strict_sku_source_and_missing_fallback() -> None:
    """ai 模式下 strict_sku_source 不重绘；没有可用参考图时也不重绘。"""
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    records = [{"sku_id": "A", "attributes": {}, "image_url": None}]
    strict_draft = {"preview_overrides": {"variant_image_mode": "ai", "strict_sku_source": True}}
    assert PreviewImageService._sku_redraw_link(
        service,
        draft_id=7,
        records=records,
        sku_state={"judged": False},
        draft=strict_draft,
        manual_keys=set(),
        fallback_image="https://cdn/main.jpg",
        mode="ai",
    ) is None

    no_fallback_draft = {"preview_overrides": {"variant_image_mode": "ai"}}
    assert PreviewImageService._sku_redraw_link(
        service,
        draft_id=7,
        records=records,
        sku_state={"judged": False},
        draft=no_fallback_draft,
        manual_keys=set(),
        fallback_image="",
        mode="ai",
    ) is None


class _FakeRedraw:
    def __init__(self, urls: dict[tuple[int, str], str]) -> None:
        self.urls = urls
        self.calls: list[dict] = []

    def redraw(self, links, *, workspace_id, budget_key, publish=True, timeout_seconds=None):
        self.calls.append(
            {
                "links": links,
                "workspace_id": workspace_id,
                "budget_key": budget_key,
                "timeout_seconds": timeout_seconds,
            }
        )
        return dict(self.urls)


def _preview_service_with_redraw(redraw_service) -> object:
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service = object.__new__(PreviewImageService)
    service.sku_redraw = redraw_service
    service.finalize_export_timeout_seconds = 600
    return service


def _ai_row_and_draft():
    row = {
        "preview_overrides": {
            "variant_image_mode": "ai",
            "variant_image_urls": {"M": "https://cos/manual-m.jpg"},
        },
        "source_variant_records": [
            {"sku_id": "A", "image_url": "https://cdn/a.jpg"},
            {"sku_id": "B", "image_url": "https://cdn/a.jpg"},
            {"sku_id": "M", "image_url": "https://cdn/m.jpg"},
            {"sku_id": "N", "image_url": ""},
        ],
    }
    draft = {
        "id": 9,
        "sku_availability_raw": None,
        "raw_payload": {"source_image_urls": ["https://cdn/main.jpg"]},
        "preview_overrides": {"variant_image_mode": "ai"},
    }
    return row, draft


def test_apply_sku_redraw_rows_ai_mode_writes_redrawn_urls_and_keeps_manual() -> None:
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    row, draft = _ai_row_and_draft()
    redraw = _FakeRedraw(
        {
            (9, "A"): "https://cos/redraw-a.jpg",
            (9, "B"): "https://cos/redraw-a.jpg",
            (9, "N"): "https://cos/redraw-main.jpg",
        }
    )
    service = _preview_service_with_redraw(redraw)

    PreviewImageService.apply_sku_redraw_rows(
        service, [row], [9], {9: draft}, "local", task_id=5,
    )

    assert len(redraw.calls) == 1
    call = redraw.calls[0]
    assert call["workspace_id"] == "local"
    assert call["budget_key"] == "local:task:5"
    assert call["timeout_seconds"] == 300.0
    assert [slot.variant_key for slot in call["links"][0].slots] == ["A", "B", "N"]
    assert row["preview_overrides"]["variant_image_urls"] == {
        "M": "https://cos/manual-m.jpg",
        "A": "https://cos/redraw-a.jpg",
        "B": "https://cos/redraw-a.jpg",
        "N": "https://cos/redraw-main.jpg",
    }


def test_apply_sku_redraw_rows_ai_mode_skips_when_redraw_fails_or_mode_disabled() -> None:
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    row, draft = _ai_row_and_draft()
    empty = _FakeRedraw({})
    service = _preview_service_with_redraw(empty)
    PreviewImageService.apply_sku_redraw_rows(service, [row], [9], {9: draft}, "local")
    assert len(empty.calls) == 1
    assert row["preview_overrides"]["variant_image_urls"] == {"M": "https://cos/manual-m.jpg"}

    # main 模式不重绘、不烧额度。
    main_row, main_draft = _ai_row_and_draft()
    main_row["preview_overrides"]["variant_image_mode"] = "main"
    main_draft["preview_overrides"]["variant_image_mode"] = "main"
    main_redraw = _FakeRedraw({(9, "A"): "https://cos/redraw-a.jpg"})
    PreviewImageService.apply_sku_redraw_rows(
        _preview_service_with_redraw(main_redraw), [main_row], [9], {9: main_draft}, "local",
    )
    assert main_redraw.calls == []
    assert main_row["preview_overrides"]["variant_image_urls"] == {"M": "https://cos/manual-m.jpg"}

    # 草稿 strict_sku_source 跳过 ai 重绘。
    strict_row, strict_draft = _ai_row_and_draft()
    strict_draft["preview_overrides"]["strict_sku_source"] = True
    strict_redraw = _FakeRedraw({(9, "A"): "https://cos/redraw-a.jpg"})
    PreviewImageService.apply_sku_redraw_rows(
        _preview_service_with_redraw(strict_redraw), [strict_row], [9], {9: strict_draft}, "local",
    )
    assert strict_redraw.calls == []
    assert strict_row["preview_overrides"]["variant_image_urls"] == {"M": "https://cos/manual-m.jpg"}


def test_cached_sku_redraw_urls_honours_ai_mode() -> None:
    from types import SimpleNamespace

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    class _Cache:
        def cached_panels_for_draft(self, draft_id: int) -> dict[str, bytes]:
            return {"A": b"panel-a", "B": b"panel-b"}

    fake = SimpleNamespace(
        sku_redraw=_Cache(),
        _sku_redraw_link_fallback=lambda _draft: "https://img/main.jpg",
        _publish_bytes_best_effort=lambda content, content_type, workspace_id: (
            "https://cos/redraw-a.jpg" if content == b"panel-a" else "https://cos/redraw-b.jpg"
        ),
    )
    records = [
        {"sku_id": "A", "image_url": "https://img/a.jpg"},
        {"sku_id": "B", "image_url": "https://img/b.jpg"},
    ]
    ai_draft = {"id": 7, "preview_overrides": {"variant_image_mode": "ai"}}
    assert PreviewImageService.cached_sku_redraw_urls(fake, ai_draft, records, "local") == {
        "A": "https://cos/redraw-a.jpg",
        "B": "https://cos/redraw-b.jpg",
    }


def test_reference_url_drops_cdn_thumbnail_pipeline() -> None:
    """采集 SKU 图带 imageMogr2 缩略管道（实测 50x50 AVIF）时必须取回原图再送生图。"""
    from wh_local.modules.product_processing.infrastructure.media import _normalize_reference_url

    thumb = (
        "https://img.kwcdn.com/product/fancy/d0442a62.jpg"
        "?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E"
    )
    assert (
        _normalize_reference_url(thumb)
        == "https://img.kwcdn.com/product/fancy/d0442a62.jpg"
    )
    # 纯 imageView2 管道仍提升为 1200px JPEG。
    assert (
        _normalize_reference_url("https://img.kwcdn.com/a.jpeg?imageView2/2/w/180/q/70/format/avif")
        == "https://img.kwcdn.com/a.jpeg?imageView2/2/w/1200/q/90"
    )
    # 已无查询串、或带签名等额外参数的原样返回。
    plain = "https://img.kwcdn.com/product/fancy/d0442a62.jpg"
    assert _normalize_reference_url(plain) == plain
    signed = f"{plain}?imageMogr2/thumbnail/50x&sign=abc"
    assert _normalize_reference_url(signed) == signed


def test_redraw_sends_original_reference_urls(tmp_path) -> None:
    """重绘把参考图提升成原图 URL 后再生图，避免缩略图把成品拖糊。"""
    media = _FakeMedia()
    service, _published = _service(tmp_path, media)
    link = _link(
        1,
        [
            _slot(
                1,
                "A",
                "https://img.kwcdn.com/product/fancy/a.jpg"
                "?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E",
            ),
        ],
    )
    captured: list[list[str]] = []

    def _generate(**kwargs):
        captured.append(list(kwargs.get("reference_values") or []))
        return SimpleNamespace(content=_grid_bytes(("red", "green", "blue", "yellow")))

    media.generate = _generate  # type: ignore[method-assign]

    result = service.redraw([link], workspace_id="local", budget_key="t1")

    assert len(result) == 1
    assert captured == [["https://img.kwcdn.com/product/fancy/a.jpg"]]


def _center_rgb(content: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(content)) as opened:
        return opened.convert("RGB").getpixel((400, 400))


def _is_color(actual: tuple[int, int, int], expected: tuple[int, int, int], tol: int = 16) -> bool:
    return all(abs(a - b) <= tol for a, b in zip(actual, expected))


def test_preview_panel_prefers_variant_key_over_image_url(tmp_path) -> None:
    """同组里先按变种键精确命中；image_url 兜底不能抢走排序靠前的格子的面板。"""
    service, _published = _service(tmp_path, _FakeMedia())
    group = sku_redraw.build_groups([_grid_link()], max_groups=20)[0]

    panel_b = service.preview_panel(
        group, "B", workspace_id="local", budget_key="t1", image_url="https://cdn/a.jpg",
    )
    panel_a = service.preview_panel(
        group, "A", workspace_id="local", budget_key="t1", image_url="https://cdn/a.jpg",
    )

    assert panel_b is not None and panel_a is not None
    assert _is_color(_center_rgb(panel_a), (255, 0, 0))
    assert _is_color(_center_rgb(panel_b), (0, 128, 0))


def test_preview_panel_shared_image_variant_matches_by_url(tmp_path) -> None:
    """同图多变种被去重后，非槽位变种按原图 URL 复用同一格成品。"""
    service, _published = _service(tmp_path, _FakeMedia())
    group = sku_redraw.build_groups([_grid_link()], max_groups=20)[0]

    shared = service.preview_panel(
        group, "A2", workspace_id="local", budget_key="t1", image_url="https://cdn/a.jpg",
    )
    panel_a = service.preview_panel(
        group, "A", workspace_id="local", budget_key="t1", image_url="https://cdn/a.jpg",
    )

    assert shared is not None and shared == panel_a
    assert _is_color(_center_rgb(shared), (255, 0, 0))


def test_sku_redraw_preview_resolves_variant_url_with_keyword_get_draft(tmp_path) -> None:
    """回归：get_draft 的 workspace_id 是仅关键字参数；传错会静默退到第一位变种面板。"""
    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    service, _published = _service(tmp_path, _FakeMedia())
    group = sku_redraw.build_groups([_grid_link()], max_groups=20)[0]

    class _Repo:
        calls = 0

        def get_draft(self, draft_id: int, *, workspace_id: str = "local") -> dict:
            _Repo.calls += 1
            return {
                "raw_payload": {
                    "source_variant_records": [
                        {"sku_id": key, "image_url": f"https://cdn/{key.lower()}.jpg"}
                        for key in ("A", "B", "C", "D")
                    ]
                    + [{"sku_id": "A2", "image_url": "https://cdn/a.jpg"}],
                },
            }

    stub = object.__new__(PreviewImageService)
    stub.sku_redraw = service
    stub.product_repository = _Repo()  # type: ignore[assignment]
    seen_tasks = []

    def groups_for_draft(draft_id, workspace_id, *, mode=None, task_id=None):
        seen_tasks.append(task_id)
        return [group], "t1"

    stub._sku_redraw_groups_for_draft = groups_for_draft  # type: ignore[method-assign]

    panel_b = PreviewImageService.sku_redraw_preview(stub, 1, "B", "local", mode="ai", task_id=42)
    assert seen_tasks == [42]
    panel_shared = PreviewImageService.sku_redraw_preview(stub, 1, "A2", "local", mode="ai")
    panel_d = PreviewImageService.sku_redraw_preview(stub, 1, "D", "local", mode="ai")

    assert _Repo.calls == 3
    assert panel_b is not None and panel_d is not None and panel_shared is not None
    assert _is_color(_center_rgb(panel_shared), (255, 0, 0))
    assert _is_color(_center_rgb(panel_b), (0, 128, 0))
    assert _is_color(_center_rgb(panel_d), (255, 255, 0))


def test_workbooks_ai_mode_falls_back_to_main_and_prefers_override() -> None:
    """ai 模式：店小秘规格图/妙手 sku_image 用重绘 URL，缺省回退商品主图，不导出规格原图。"""
    from wh_local.modules.product_processing.domain.workbooks import (
        _dxm_export_rows,
        _miaoshou_row_values,
    )

    def _row(overrides: dict) -> dict:
        return {
            "product_draft_id": 1,
            "skc": "SKC-1",
            "sku": "SKU-1",
            "optimized_title": "Title",
            "description": "DURABLE MATERIAL - Made of stainless steel.",
            "image_url": "https://src.example.com/main.jpg",
            "source_url": "https://src.example.com/product",
            "source_image_urls": ["https://src.example.com/1.jpg"],
            "source_detail_image_urls": ["https://src.example.com/d1.jpg"],
            "source_attributes": [],
            "variant_value_translations": {},
            "cost": 40.0,
            "declared_price": 160.0,
            "suggested_price": 40.0,
            "product_dimensions": {"length_cm": 20, "width_cm": 15, "height_cm": 10, "weight_g": 300},
            "stock": 50,
            "carousel_image_paths": [
                f"https://cos.example.com/c{index}.jpg" for index in range(1, 5)
            ],
            "detail_image_paths": ["https://cos.example.com/detail.jpg"],
            "status": "completed",
            "source_variant_records": [
                {"sku_id": "A", "attributes": {"Color": "Red"}, "image_url": "https://src.example.com/sku-a.jpg"},
                {"sku_id": "B", "attributes": {"Color": "Blue"}, "image_url": "https://src.example.com/sku-b.jpg"},
            ],
            "preview_overrides": overrides,
        }

    main_image = "https://cos.example.com/c1.jpg"
    row = _row({"variant_image_mode": "ai", "variant_image_urls": {"A": "https://cos/redraw-a.jpg"}})
    dxm_rows = _dxm_export_rows(row)
    assert [values[8] for values in dxm_rows] == ["https://cos/redraw-a.jpg", main_image]

    general = _miaoshou_row_values(row, "general")
    apparel = _miaoshou_row_values(row, "apparel")
    assert general[0][19] == "https://cos/redraw-a.jpg"
    assert general[1][19] == main_image
    assert apparel[0][17] == "https://cos/redraw-a.jpg"
    assert apparel[1][17] == main_image

    # 未生成 / 失败：全部回退主图，绝不导出规格原图。
    fallback_row = _row({"variant_image_mode": "ai"})
    assert [values[8] for values in _dxm_export_rows(fallback_row)] == [main_image, main_image]
    general = _miaoshou_row_values(fallback_row, "general")
    assert [values[19] for values in general] == [main_image, main_image]
    assert "sku-a.jpg" not in str(general) and "sku-b.jpg" not in str(general)
