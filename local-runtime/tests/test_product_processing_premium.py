"""精选处理（第一版形态）：排版层 + 提示词层的行为测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain.premium_composer import (
    MarketingCopy,
    compose_feature_cards,
    compose_marketing_image,
    filter_copy,
)
from wh_local.modules.product_processing.domain.marketing_gen import (
    build_prompt,
    pick_best,
)
from wh_local.modules.product_processing.domain.premium_prompts import (
    fallback_copy,
    parse_copy_response,
    parse_copy_set_response,
)


def _photo_bytes(side: int = 800, color=(200, 200, 200)) -> bytes:
    image = Image.new("RGB", (side, side), color)
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def test_filter_copy_removes_banned_words() -> None:
    assert filter_copy("The Best No.1 perfect cutter") == "The cutter"
    assert "guaranteed" not in filter_copy("100% guaranteed sharp").lower()


def test_parse_copy_response_tolerates_markdown_fence() -> None:
    text = '```json\n{"headline": "Sharp And Durable", "subline": "Cuts steel wire with ease"}\n```'
    copy = parse_copy_response(text)
    assert copy is not None
    assert copy.headline == "Sharp And Durable"
    assert copy.subline == "Cuts steel wire with ease"


def test_parse_copy_response_rejects_garbage() -> None:
    assert parse_copy_response("sorry I cannot help") is None
    assert parse_copy_response("") is None
    assert parse_copy_response('{"subline": "no headline"}') is None


def test_parse_copy_response_reads_numbered_benefits() -> None:
    """侧栏优点行：标题+解释都要；中文标题丢弃、超长按词截断、最多 5 条。"""
    text = (
        '{"headline": "SMALL SIZE BIG CONTROL", "subline": "s", "bullets": [], '
        '"benefits": ['
        '{"title": "Fast Cut", "detail": "Cuts wire cleanly in one squeeze"},'
        '{"title": "中文标题", "detail": "x"},'
        '{"title": "Rust Proof", "detail": "Stays clean after years of outdoor use"},'
        '{"title": "T4", "detail": "d4"},{"title": "T5", "detail": "d5"},'
        '{"title": "T6", "detail": "d6"}]}'
    )
    copy = parse_copy_response(text)
    assert copy is not None
    assert copy.benefits[0] == ("Fast Cut", "Cuts wire cleanly in one squeeze")
    assert all(title.isascii() for title, _detail in copy.benefits)
    assert len(copy.benefits) == 5, "最多保留 5 条，超出的截断"
    assert all(len(detail) <= 60 for _title, detail in copy.benefits)


def test_parse_copy_set_response_reads_benefits_per_layout() -> None:
    text = (
        '{"copies": [{"key": "side_rail", "headline": "A B C", "subline": "x", '
        '"bullets": [], "benefits": [{"title": "Rust Proof", '
        '"detail": "Stays clean after years of use"}]}]}'
    )
    parsed = parse_copy_set_response(text, ["side_rail"])
    assert parsed["side_rail"].benefits == [
        ("Rust Proof", "Stays clean after years of use")
    ]


def test_fallback_copy_uses_title_without_inventing() -> None:
    copy = fallback_copy("Industrial Steel Wire Cutter Pliers Heavy Duty Tool For Home")
    assert copy.headline.startswith("Industrial")
    assert len(copy.headline.split()) <= 8
    assert copy.subline == ""


def test_compose_marketing_image_outputs_square_jpeg() -> None:
    for template in ("headline_hero", "action_proof", "icon_grid", "material_strip", "use_cases"):
        data = compose_marketing_image(
            _photo_bytes(),
            template,
            MarketingCopy(headline="Sharp And Smooth\nStrong Shearing", subline="Cuts steel wire with ease"),
        )
        image = Image.open(BytesIO(data))
        assert image.size == (1600, 1600)
        assert data[:2] == b"\xff\xd8"  # JPEG magic


def test_compose_rejects_unknown_template() -> None:
    try:
        compose_marketing_image(_photo_bytes(), "nope", MarketingCopy(headline="x"))
    except ValueError as exc:
        assert "未知版式" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("未知版式没有报错")


def test_prompt_is_short_and_reference_driven() -> None:
    """v2：短提示词——只写构图/光，产品靠参考图（不再堆长合同）。"""
    prompt = build_prompt("headline_hero")
    assert len(prompt) < 2800
    assert "reference images" in prompt
    assert "empty seamless backdrop" in prompt
    assert "HARD RULES" not in prompt
    # 末尾保留产品类别约束；画面终检的硬规则已由 MEDIA_RULES / frame-fit 覆盖。
    assert prompt.rstrip().endswith("Photorealistic.")
    assert "8% empty background" in prompt


def test_display_prompts_empty_the_product_but_scene_prompts_keep_contents() -> None:
    """商品展示图里商品必须空（参考图里的衣服是陈列道具）；使用场景图保留内容物。"""
    for template in ("headline_hero", "icon_grid", "side_rail", "white_main", "feature_strip"):
        assert "not part of the product" in build_prompt(template), template
    for template in ("use_cases", "action_proof", "infographic_details"):
        assert "not part of the product" not in build_prompt(template), template


def test_people_ok_no_face_is_the_global_marketing_rule() -> None:
    """精选处理全局人物口径（用户确认）：可以出现人，尽量不露脸；确需正面图时
    可用口罩/墨镜/围巾/帽檐等生活物品把脸挡住。

    所有版式的生图提示词统一该口径；两个例外保持纯商品：白底主图（平台主图/
    抠图用途）与套装模式（套装精选不能有模特）。判定层（择优/终检）按同一
    口径放行，否则人物会被 QC 当成多余物体误杀。
    """
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_composed_messages,
    )

    for template in ("headline_hero", "infographic_details", "feature_cards"):
        prompt = build_prompt(template)
        assert "A person may wear or use the product" in prompt, template
        assert "never show a visible face" in prompt, template
        assert "cover it with a mask" in prompt, template
        # 人物图保持不露脸；身份由人物使用图专用提示词进一步锁定。
        assert "visible face" in prompt, template
        assert "American adult" not in prompt, template
        assert "No people, no models" not in prompt, template
    # 白底主图与套装仍禁人物
    assert "No people, no models" in build_prompt("white_main")
    assert "No people, no models" in build_prompt("headline_hero", set_count=2)

    messages = verify_composed_messages(
        ["data:image/jpeg;base64,AA"], "data:image/jpeg;base64,BB", "S1", people_ok=True
    )
    people_qc = messages[1]["content"][-1]["text"]
    assert "visible face or a full body is a failure" in people_qc
    assert "fully covered by a mask" in people_qc  # 遮住脸的正面图放行
    strict_qc = verify_composed_messages(
        ["data:image/jpeg;base64,AA"], "data:image/jpeg;base64,BB", "S1"
    )[1]["content"][-1]["text"]
    assert "visible face" not in strict_qc


def test_pick_best_falls_back_to_first_on_error() -> None:
    candidates = [b"a", b"b", b"c"]

    def broken(_msgs):
        raise RuntimeError("vision down")

    assert pick_best(candidates, complete=broken) == 0
    assert pick_best([b"only"], complete=broken) == 0
    assert pick_best(candidates, complete=lambda _m: '{"best": 2}') == 2
    assert pick_best(candidates, complete=lambda _m: '{"best": 7}') == 0


def test_compose_feature_cards_layout() -> None:
    hero = _photo_bytes()
    card = _photo_bytes(400, (60, 60, 60))
    out = compose_feature_cards(
        hero,
        [(card, "Wire Stripping"), (card, "Crimping"), (card, "Cutting"), (card, "Twisting")],
        MarketingCopy(headline="Precision Working Head", subline="Designed for control"),
        [
            {"label": label, "x": 250 + index * 150, "y": 300 + index * 100, "crop": [0.2, 0.2, 0.4, 0.4]}
            for index, label in enumerate(("Wire Stripping", "Crimping", "Cutting", "Twisting"))
        ],
    )
    image = Image.open(BytesIO(out))
    assert image.size == (1600, 1600)
    assert out[:2] == b"\xff\xd8"


def test_batch_hook_passes_real_task_id() -> None:
    """批次里调营销图生成必须传真实 task_id（曾把 draft_id 当 task_id，三张全丢）。"""
    import re
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")
    assert re.search(
        r"_generate_marketing_images\(\s*\n\s*task_id,\s*\n\s*draft\[\"id\"\]",
        source,
    ), "批次挂载处必须用 task_id 调 _generate_marketing_images"


def test_marketing_replaces_plain_four_grid() -> None:
    """精选处理替代普通四宫格：选了精选版式后不得再产出四宫格裁剪图。

    这条链路很长，无法单测整段；用源码守卫钉住三处关键判定，防止后续改动
    把四宫格又加回来（或让精选图退回"追加"而不是"替代"）。
    """
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")

    assert "marketing_replaces_grid = marketing_enabled and not preflight_only" in source, (
        "必须由 marketing_images 推导出「精选替代四宫格」标志"
    )
    assert source.count("and not marketing_replaces_grid") >= 2, (
        "need_grid 与 need_detail 都必须被 marketing_replaces_grid 关掉"
    )
    assert (
        "if marketing_enabled and not preflight_only and not grid_source_fallback:" in source
    ), "精选生成不能再依赖 grid_image_paths（否则没有四宫格就不出精选图）"
    assert "list(marketing_paths)" in source and "if need_grid" in source, (
        "精选替代四宫格时轮播应直接用精选图，而不是追加"
    )


def test_marketing_auto_generates_detail_photo_and_copies_it_into_carousel() -> None:
    """精选流程每次自动生成详情图；只有质检通过的详情图才能同步进轮播。

    预检页已删掉「更新详情图」按钮，所以详情图必须在任务处理时自动产出；
    用户口径（2026-12-05）：详情图成功了才能进轮播，qc_failed 的失败候选
    只留在详情图清单里人工复核，不能带病进轮播。用源码守卫钉住这两条行为。
    """
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")

    assert "detail_images:auto-failed:" in source, "精选分支必须自动发起详情图生成"
    assert "grid_image_paths = [*grid_image_paths, *carousel_details]" in source, (
        "自动生成的详情图必须按质检结果筛选后追加进轮播"
    )
    assert "review_status_for_preview_url(" in source, (
        "筛选依据必须来自详情图资产的质检状态，而不是无条件追加"
    )
    assert "_generate_person_usage_photo(" in source, (
        "单件精选必须自动生成详情图第二张：人物使用图"
    )
    assert "detail_images_via_ai = auto_detail_via_ai or person_via_ai" in source, (
        "普通详情图或人物使用图任一走 AI，都要如实记 detail_images:ai"
    )
    assert "+ (0 if is_set_mode else 2)  # 自动详情图（普通 + 人物使用）" in source, (
        "生图配额必须为普通详情图与人物使用图各预留 1 个名额"
    )
    assert source.count("limit=(4 if") >= 2, (
        "批量入口与单图入口必须给细节标注准备最多 4 个定位"
    )


def test_marketing_detail_limit_matches_merged_annotation_layout() -> None:
    """合并版细节标注最多识别/裁切四个点；套装件卡沿用独立链路。"""
    from wh_local.modules.product_processing.service import _marketing_detail_limit

    assert _marketing_detail_limit(["feature_cards"]) == 4
    assert _marketing_detail_limit(["infographic_hero"]) == 3
    assert _marketing_detail_limit(["headline_hero", "infographic_hero"]) == 3
    assert _marketing_detail_limit(["feature_cards", "infographic_hero"]) == 4
    assert _marketing_detail_limit(["set_lineup"], is_set_mode=True) == 3


def test_compose_callout_ring_with_and_without_coords() -> None:
    from wh_local.modules.product_processing.domain.premium_composer import compose_callout_ring

    copy = MarketingCopy(headline="RATCHET SELF-LOCKING", subline="Powerful grip")
    hero = _photo_bytes(1200, (40, 40, 44))
    out = compose_callout_ring(
        hero,
        [
            {"label": "RATCHET LOCK", "x": 420, "y": 300},
            {"label": "FORGED STEEL", "x": 620, "y": 260},
            {"label": "GRIP", "x": 500, "y": 700},
        ],
        copy,
    )
    assert Image.open(BytesIO(out)).size == (1600, 1600)
    # 无坐标也不炸：退化为编号列表
    fallback = compose_callout_ring(hero, [{"label": "No Coords", "x": -1, "y": -1}], copy)
    assert Image.open(BytesIO(fallback)).size == (1600, 1600)
    # 一个部位都没标出来（视觉模型失败）：走独立的编号圆环版式，
    # 不能再输出与 headline_hero 相同的画面。
    empty = compose_callout_ring(hero, [], copy)
    assert Image.open(BytesIO(empty)).size == (1600, 1600)
    assert empty != compose_marketing_image(hero, "headline_hero", copy)


def test_feature_strip_labels_never_overflow_their_cell() -> None:
    from wh_local.modules.product_processing.domain.premium_composer import (
        _fit_label_to_cell,
    )
    from PIL import ImageDraw

    draw = ImageDraw.Draw(Image.new("RGB", (1600, 400)))
    max_width = 300
    text, font = _fit_label_to_cell(
        draw, "Complete 3-Piece Set With Hardened Alloy Steel", base_size=38, max_width=max_width
    )
    assert draw.textlength(text, font=font) <= max_width
    assert text.endswith("…") or "Complete" in text


def test_marketing_vision_data_url_downscales_large_hero() -> None:
    """标注请求发的是压缩图：2048 原图 base64 后容易触发上游 413/超时。"""
    import base64

    from wh_local.modules.product_processing.service import ProductProcessingService

    service = object.__new__(ProductProcessingService)
    data_url = service._marketing_vision_data_url(_photo_bytes(2048))
    assert data_url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(BytesIO(raw)) as image:
        assert max(image.size) <= 1280


def test_marketing_callout_reports_failure_reason(monkeypatch) -> None:
    """callout 失败必须写清原因（任务 56 只剩 parts0，查不出超时还是 413）。"""
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.service import ProductProcessingService

    class _Boom:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs):
            raise doubao_ark.DoubaoArkError(
                "gateway exploded", error_kind="provider_http", retryable=False
            )

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _Boom)
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    assert service._marketing_callout_parts(_photo_bytes(400), ai_notes=notes) == []
    assert any(note.startswith("marketing:callout:error:provider_http") for note in notes)


def test_marketing_callout_reports_unparseable_response(monkeypatch) -> None:
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.service import ProductProcessingService

    class _Prose:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs):
            return "Sure! This tool has several notable parts."

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _Prose)
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    assert service._marketing_callout_parts(_photo_bytes(400), ai_notes=notes) == []
    assert "marketing:callout:no-parts-in-response" in notes


def test_build_prompt_appends_category_fragment() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        MEDIA_RULES,
        build_prompt,
    )

    prompt = build_prompt("feature_cards", "hand_tools")
    # auto 默认明亮影棚（不出暗黑环境图）；暗色片段只在显式选 dark 时拼入
    assert "Bright editorial studio" in prompt
    assert "Dark industrial studio" not in prompt
    dark_prompt = build_prompt("feature_cards", "hand_tools", style_template="dark")
    assert "Dark industrial studio" in dark_prompt
    assert MEDIA_RULES in prompt
    # 未命中品类（general/空）保持旧提示词不变
    assert build_prompt("headline_hero", "general") == build_prompt("headline_hero")
    # 大字卖点 = 平面海报照片语言（纯色无缝底、零环境），不拼品类氛围片段，
    # 与「使用场景图」的生活实拍彻底区分（用户反馈两张撞了）。
    poster = build_prompt("headline_hero", "hand_tools")
    assert "Flat poster studio" in poster
    assert "Bright editorial studio" not in poster


def test_parse_category_response_validates_taxonomy() -> None:
    from wh_local.modules.product_processing.domain.premium_prompts import (
        parse_category_response,
    )

    assert parse_category_response(
        '{"category_id": "hand_tools", "confidence": "high", "reason": "pliers"}'
    ) == ("hand_tools", "high")
    assert parse_category_response('```json\n{"category_id":"apparel_accessories"}\n```') == (
        "apparel_accessories",
        "",
    )
    assert parse_category_response('{"category_id": "not_a_category"}') == ("", "")
    assert parse_category_response("no json here") == ("", "")


def test_marketing_category_uses_confident_vision(monkeypatch) -> None:
    from wh_local.modules.product_processing.service import ProductProcessingService

    monkeypatch.setattr(
        ProductProcessingService,
        "_marketing_vision_category",
        lambda self, *, title, reference_urls: ("hand_tools", "high"),
    )
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    picked = service._marketing_category_id(
        title="重型工业铁皮剪刀",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        ai_notes=notes,
    )

    assert picked == "hand_tools"
    assert "marketing:category:hand_tools:vision" in notes


def test_marketing_category_falls_back_to_rule_when_vision_is_low(monkeypatch) -> None:
    from wh_local.modules.product_processing.service import ProductProcessingService

    monkeypatch.setattr(
        ProductProcessingService,
        "_marketing_vision_category",
        lambda self, *, title, reference_urls: ("general", "low"),
    )
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    picked = service._marketing_category_id(
        title="工业级高硬度钳子三件套钢丝钳8寸老虎钳",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        ai_notes=notes,
    )

    assert picked == "hand_tools"  # 规则命中优先于低置信视觉
    assert "marketing:category:hand_tools:rule" in notes


def test_marketing_category_survives_vision_failure(monkeypatch) -> None:
    from wh_local.modules.product_processing.service import ProductProcessingService

    def boom(self, *, title, reference_urls):
        raise RuntimeError("vision down")

    monkeypatch.setattr(ProductProcessingService, "_marketing_vision_category", boom)
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    picked = service._marketing_category_id(
        title="工业级高硬度钳子三件套",
        category="工具",
        reference_urls=["https://img.example/a.jpg"],
        ai_notes=notes,
    )

    assert picked == "hand_tools"
    assert any(note.startswith("marketing:category-vision-failed:") for note in notes)
    assert "marketing:category:hand_tools:rule" in notes


def test_render_blocks_passes_category_into_hero_prompt() -> None:
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        plan_for,
        render_blocks,
    )

    prompts: list[str] = []

    def fake_render(prompt: str, _refs: list[str], _count: int = 1) -> bytes:
        prompts.append(prompt)
        return _photo_bytes(400)

    render_blocks(
        plan=plan_for("icon_grid"),
        copy=MarketingCopy(headline="TOUGH", subline=""),
        refs=["https://img.example/a.jpg"],
        render=fake_render,
        category_id="hand_tools",
    )

    assert prompts and "Bright editorial studio" in prompts[0]


def test_detail_layout_is_skipped_when_part_coords_missing() -> None:
    """部位坐标缺失时细节块是自由重画的（歪图），这类版式宁可不产出。"""
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )

    notes: list[str] = []
    composed = compose(
        plan=plan_for("feature_strip"),
        copy=MarketingCopy(headline="TOUGH", subline=""),
        blocks={
            "hero": _photo_bytes(400),
            "details": [(_photo_bytes(400), "A"), (_photo_bytes(400), "B")],
            "detail_source": "label",
        },
        engine_notes=notes,
    )

    assert composed is None
    assert notes == ["feature_strip:skipped:no-part-coords"]


def test_white_main_plan_and_prompt() -> None:
    """白底主图：独立版式，提示词固定正立/正面/全身/纯白底，供尺寸画布使用。"""
    from wh_local.modules.product_processing.domain.marketing_pipeline import PLANS

    assert "white_main" in PLANS
    prompt = build_prompt("white_main")
    assert "pure white background" in prompt
    assert "upright and centred" in prompt
    assert "whole product visible" in prompt


def test_white_main_prompt_ignores_category_fragment() -> None:
    """品类片段写的是深色工作台/室内场景，会把白底顶掉，所以白底版式必须跳过它。"""
    prompt = build_prompt("white_main", "hand_tools")
    assert "pure white background" in prompt
    assert "workbench" not in prompt.lower()


def _near_white_photo(side: int = 800) -> bytes:
    """近白渐变背景 + 中间深色方块：模拟「白底」产品图（模型给的白底常带灰阶）。"""
    image = Image.new("RGB", (side, side))
    draw = ImageDraw.Draw(image)
    for y in range(side):
        value = int(252 - 16 * y / max(1, side - 1))
        draw.line([(0, y), (side, y)], fill=(value, value, value))
    draw.rectangle(
        [side * 0.35, side * 0.2, side * 0.65, side * 0.8], fill=(40, 42, 46)
    )
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def test_white_main_normalizes_background_to_pure_white() -> None:
    from wh_local.modules.product_processing.domain.white_main import (
        white_background_main,
    )

    out = white_background_main(_near_white_photo(), side=400)
    assert out
    with Image.open(BytesIO(out)) as image:
        assert image.size == (400, 400)
        # 背景必须是真 255 白（不是模型的 236 灰）
        assert image.getpixel((0, 0)) == (255, 255, 255)
        assert image.getpixel((399, 399)) == (255, 255, 255)
        # 商品像素保持不变（没有被漂白/裁掉）
        assert min(image.getpixel((200, 200))) < 120


def test_white_main_rejects_non_white_background() -> None:
    """深色底的图不能被当成白底交付。"""
    from wh_local.modules.product_processing.domain.white_main import (
        white_background_main,
    )

    assert white_background_main(_photo_bytes(400, (30, 30, 36)), side=400) is None


def test_white_main_compose_prefers_cutout(monkeypatch) -> None:
    """有分割模型时走真抠图（商品边缘独立、白底必然 255）。"""
    from wh_local.modules.product_processing.domain import dimension_source_reuse, white_main
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )

    calls: list[str] = []
    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda _content, *, side=800, model_name="u2net": (
            calls.append(model_name) or b"cutout-jpeg"
        ),
    )

    def normalization_must_not_run(_content, *, side=1600):
        raise AssertionError("cutout 成功时不应再走归一化")

    monkeypatch.setattr(white_main, "white_background_main", normalization_must_not_run)
    notes: list[str] = []
    composed = compose(
        plan=plan_for("white_main"),
        copy=MarketingCopy(headline="TOUGH", subline=""),
        blocks={"hero": _photo_bytes(400)},
        engine_notes=notes,
    )

    assert composed == b"cutout-jpeg"
    assert calls == ["u2netp"]
    assert notes == ["white_main:cutout"]


def test_white_main_falls_back_to_normalization(monkeypatch) -> None:
    """模型缺失（抠图不可用）时退回近白背景归一化，并如实记录来源。"""
    from wh_local.modules.product_processing.domain import dimension_source_reuse, white_main
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )

    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda _content, *, side=800, model_name="u2net": None,
    )
    monkeypatch.setattr(
        white_main, "white_background_main", lambda _content, *, side=1600: b"normalized-jpeg"
    )
    notes: list[str] = []
    composed = compose(
        plan=plan_for("white_main"),
        copy=MarketingCopy(headline="TOUGH", subline=""),
        blocks={"hero": _photo_bytes(400)},
        engine_notes=notes,
    )

    assert composed == b"normalized-jpeg"
    assert notes == ["white_main:normalized"]


def test_white_main_compose_fails_closed(monkeypatch) -> None:
    """两种后处理都不可用时不出图（而不是把深色底当白底塞进轮播）。"""
    from wh_local.modules.product_processing.domain import dimension_source_reuse, white_main
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )

    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda _content, *, side=800, model_name="u2net": None,
    )
    monkeypatch.setattr(
        white_main, "white_background_main", lambda _content, *, side=1600: None
    )
    notes: list[str] = []
    composed = compose(
        plan=plan_for("white_main"),
        copy=MarketingCopy(headline="TOUGH", subline=""),
        blocks={"hero": _photo_bytes(400)},
        engine_notes=notes,
    )

    assert composed is None
    assert notes == ["white_main:no-white-background"]


def test_white_main_is_derived_locally_and_placed_in_dimension_slot() -> None:
    """白底主图不占用户版式名额，优先本地派生，且固定排到第 4 格（尺寸画布底图槽位）。"""
    from wh_local.modules.product_processing import service as service_module

    source = Path(service_module.__file__).read_text(encoding="utf-8")
    assert "item != \"white_main\"" in source
    assert "clean_product_canvas(" in source
    assert "marketing:white-main:" in source
    # 第 4 格固定白底主体图，不再用源图尺寸图替代。
    assert "rest.insert(min(3, len(rest)), white_main_path)" in source
    assert "第 4 格必须是白底主体图" in source


def test_source_dimension_image_is_copied_to_dimension_slot(monkeypatch) -> None:
    """源图有尺寸图时直接复制原图占第 4 格（只归一化白底，不重画标注）。"""

    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _value: _photo_bytes(800, (255, 255, 255))
    service._persist_media_for_preview = (
        lambda _parts, *_args, **_kwargs: ["preview://dimension"]
    )
    monkeypatch.setattr(
        ocr_gate,
        "recognize_text",
        lambda _content: ["总长 210mm", "手柄长 115mm", "钳头宽 30mm"],
    )
    notes: list[str] = []
    path = service._marketing_source_dimension_slot(
        1, 2, ["https://img.example/a.jpg"], "local", notes
    )

    assert path == "preview://dimension"
    assert "marketing:dimension:source-copy" in notes


def test_source_dimension_image_with_colored_background_is_rejected(monkeypatch) -> None:
    """深色/彩色底的尺寸图不能直接进第 4 格，必须回退白底主图。"""

    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _value: _photo_bytes(800, (20, 80, 40))
    service._persist_media_for_preview = (
        lambda _parts, *_args, **_kwargs: ["preview://dimension"]
    )
    monkeypatch.setattr(
        ocr_gate,
        "recognize_text",
        lambda _content: ["总长 210mm", "手柄长 115mm"],
    )
    notes: list[str] = []
    path = service._marketing_source_dimension_slot(
        1, 2, ["https://img.example/a.jpg"], "local", notes
    )

    assert path == ""
    assert "marketing:dimension:source-not-white" in notes


def test_compose_feature_strip() -> None:
    from wh_local.modules.product_processing.domain.premium_composer import compose_feature_strip

    hero = _photo_bytes(1200, (30, 30, 36))
    card = _photo_bytes(400, (90, 90, 96))
    out = compose_feature_strip(
        hero,
        [(card, "Wire Stripping"), (card, "Cutting"), (card, "Crimping"), (card, "Twisting")],
        MarketingCopy(headline="4-IN-1 MULTI-FUNCTION"),
    )
    assert Image.open(BytesIO(out)).size == (1600, 1600)


def test_parse_callout_response() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_callout_response

    parts = parse_callout_response(
        '{"parts": [{"label": "Jaws", "x": 400, "y": 300}, {"label": "Pivot", "x": 1200, "y": 5}]}'
    )
    assert len(parts) == 1 and parts[0]["label"] == "Jaws"
    assert parse_callout_response("nope") == []


def test_callout_prompt_requests_normalized_coordinates_and_crop_box() -> None:
    """标注提示词使用连续 0-1000 坐标，并返回包住部位的归一化裁剪框。"""
    from wh_local.modules.product_processing.domain.marketing_gen import build_callout_messages

    messages = build_callout_messages("data:image/jpeg;base64,AAAA")
    text = messages[1]["content"][1]["text"]
    assert "normalized crop box [x1,y1,x2,y2] from 0 to 1000" in text
    assert '"bbox": [<x1>,<y1>,<x2>,<y2>]' in text
    assert '"x": <0-1000>' in text and '"y": <0-1000>' in text


def test_callout_refine_prompt_and_parse() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_callout_refine_messages,
        parse_callout_refine_response,
    )

    messages = build_callout_refine_messages("data:image/jpeg;base64,AAAA", "Jaws")
    text = messages[1]["content"][1]["text"]
    assert "Jaws" in text and "0-1000" in text
    assert parse_callout_refine_response('{"x": 250, "y": 750}') == (250.0, 750.0)
    assert parse_callout_refine_response('{"x": -1, "y": -1}') is None
    assert parse_callout_refine_response("nope") is None


def test_set_count_prompt_and_set_rule() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_prompt,
        build_set_count_messages,
        parse_set_count_details,
        parse_set_count_response,
    )

    messages = build_set_count_messages("data:image/jpeg;base64,AAAA")
    text = messages[1]["content"][-1]["text"]
    assert "Count the separate product pieces" in text
    # 道具不是件：1688 图里的衣架/模特/贴纸曾被算进件数（2 件套数成 4 件）
    assert "Never count hangers" in text
    assert "stickers" in text
    assert parse_set_count_response('{"count": 3}') == 3
    assert parse_set_count_response('{"count": 99}') == 8
    assert parse_set_count_response("nope") == 1

    # 道具名整名过滤并按真实件数校正；"phone stand" 这类真商品不受影响
    count, pieces = parse_set_count_details(
        '{"count": 4, "pieces": [{"name": "hanger", "x": 100, "y": 100}, '
        '{"name": "padded jacket", "x": 300, "y": 400}, '
        '{"name": "track pants", "x": 700, "y": 500}, '
        '{"name": "display stand", "x": 900, "y": 900}]}'
    )
    assert count == 2
    assert [item["name"] for item in pieces] == ["padded jacket", "track pants"]
    count, pieces = parse_set_count_details(
        '{"count": 2, "pieces": [{"name": "phone stand"}, {"name": "cable"}]}'
    )
    assert count == 2 and [item["name"] for item in pieces] == ["phone stand", "cable"]

    prompt = build_prompt("headline_hero", set_count=3)
    assert "set of 3 separate pieces" in prompt
    assert "do not omit any" in prompt


def test_accessory_pieces_dropped_unless_listed_in_title() -> None:
    """搭配用的包/鞋不是套装件：标题没点名就剔除并校正件数（避免虚假随附声明）。"""
    from wh_local.modules.product_processing.service import (
        _drop_unlisted_accessory_pieces,
    )

    pieces = [
        {"name": "sleeveless white top", "x": 200, "y": 200},
        {"name": "white wide-leg trousers", "x": 500, "y": 400},
        {"name": "metallic clutch", "x": 700, "y": 600},
        {"name": "open-toe sandals", "x": 800, "y": 700},
    ]
    count, kept, dropped = _drop_unlisted_accessory_pieces(
        4, pieces, "2026无袖长裤套装"
    )
    assert count == 2
    assert [item["name"] for item in kept] == [
        "sleeveless white top",
        "white wide-leg trousers",
    ]
    assert dropped == ["metallic clutch", "open-toe sandals"]

    # 标题真的点名了包/鞋（如「包鞋套装」）→ 视为随附，保留
    count, kept, dropped = _drop_unlisted_accessory_pieces(
        4, pieces, "度假沙滩包鞋套装"
    )
    assert count == 4 and not dropped

    # "phone stand" 这类非配件商品不受影响；单件不处理
    assert _drop_unlisted_accessory_pieces(
        2, [{"name": "phone stand"}, {"name": "cable"}], "支架套装"
    )[0] == 2


def test_qc_prompt_requires_product_print_but_rejects_added_text() -> None:
    """与主提示词同口径：本体印刷必须复刻（缺失算失败），新增文字才算缺陷。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_composed_messages,
    )

    messages = verify_composed_messages(
        ["data:image/jpeg;base64,AAAA"], "data:image/jpeg;base64,BBBB", "S1"
    )
    text = messages[1]["content"][-1]["text"]
    assert "Ignore brand text, logos, engraved model numbers and printed markings" in text
    assert "their absence, blur or altered spelling is NOT a failure" in text
    assert "Added text that does not exist on the reference" in text
    assert "is a failure" in text
    assert "Hanging retail attachments" in text


def test_qc_tolerates_minor_deformation_of_flexible_parts() -> None:
    """QC 终检/择优不得因轻微变形判死：蝴蝶结外翘这种姿态差异曾白烧一次 Pro 重生成。

    用户确认「稍微变形一点点没有关系」：柔性部件（系带/绳/褶皱）的姿态、朝向差异
    和轻微变形都放行；只有缺件/多件/部件形状或数量变化/换色才判失败。
    """
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _SELECT_USER,
        verify_composed_messages,
    )

    text = verify_composed_messages(
        ["data:image/jpeg;base64,AAAA"], "data:image/jpeg;base64,BBBB", "S1"
    )[1]["content"][-1]["text"]
    assert "slight deformation" in text and "NOT failures" in text
    assert "no deformation," not in text  # 旧的零容忍措辞不得回来
    assert "acceptable" in _SELECT_USER


def test_marketing_callout_refines_grid_anchor(monkeypatch) -> None:
    """第二段把锚点裁出来放大后再定位，坐标要能映射回整图。"""
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.service import ProductProcessingService

    calls: list[str] = []

    class _Fake:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, messages, timeout=None):
            content = messages[1]["content"]
            text = content[-1]["text"] if isinstance(content, list) else ""
            if "close-up crop" in text:
                calls.append("refine")
                return '{"x": 833, "y": 167}'
            calls.append("grid")
            return '{"parts": [{"label": "Jaws", "x": 500, "y": 500}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _Fake)
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    parts = service._marketing_callout_parts(_photo_bytes(400), ai_notes=notes)

    assert len(parts) == 1 and parts[0]["label"] == "Jaws"
    assert calls.count("grid") == 1 and calls.count("refine") == 1
    # 锚点 (0.5,0.5) → 裁 (0.33..0.67)，局部 (833,167) 映射回整图约 (613,387)
    assert abs(parts[0]["x"] - 613.2) < 1.0
    assert abs(parts[0]["y"] - 386.8) < 1.0
    assert any(note.startswith("marketing:callout:refined:1/1") for note in notes)


def test_marketing_callout_drops_coarse_parts_when_refine_unconfirmed(monkeypatch) -> None:
    """精修不成功的粗锚点坐标会乱指，必须丢弃（版式退化成编号列表）。"""
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.service import ProductProcessingService

    class _Fake:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, messages, timeout=None):
            content = messages[1]["content"]
            text = content[-1]["text"] if isinstance(content, list) else ""
            if "close-up crop" in text:
                # Jaws 精修成功；Pivot 模型说看不见（保留的粗坐标不能画）
                return '{"x": 300, "y": 700}' if "Jaws" in text else "cannot see"
            return (
                '{"parts": [{"label": "Jaws", "x": 500, "y": 500},'
                ' {"label": "Pivot", "x": 167, "y": 167}]}'
            )

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _Fake)
    service = object.__new__(ProductProcessingService)
    notes: list[str] = []

    parts = service._marketing_callout_parts(_photo_bytes(400), ai_notes=notes)

    assert len(parts) == 1 and parts[0]["label"] == "Jaws"
    assert "precise" not in parts[0]
    assert any(note.startswith("marketing:callout:dropped-coarse:1") for note in notes)

    # 精修全挂：整体退化为空表（编号列表兜底），绝不画粗坐标
    class _AllFail(_Fake):
        def complete(self, messages, timeout=None):
            content = messages[1]["content"]
            text = content[-1]["text"] if isinstance(content, list) else ""
            if "close-up crop" in text:
                return "cannot see"
            return '{"parts": [{"label": "Jaws", "x": 500, "y": 500}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _AllFail)
    assert service._marketing_callout_parts(_photo_bytes(400), ai_notes=[]) == []


def test_reference_select_prompt_and_parse() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_reference_select_messages,
        parse_reference_select_response,
    )

    messages = build_reference_select_messages(
        ["data:image/jpeg;base64,AAAA", "data:image/jpeg;base64,BBBB"]
    )
    text = messages[1]["content"][-1]["text"]
    assert "no text" in text and "collage" in text
    assert parse_reference_select_response('{"best": [1, 0]}', 2) == [1, 0]
    assert parse_reference_select_response('{"best": [5]}', 2) == []
    assert parse_reference_select_response("nope", 2) == []


def test_detail_pick_prompt_and_parse() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_detail_pick_messages,
        parse_detail_pick_response,
    )

    messages = build_detail_pick_messages(
        ["data:image/jpeg;base64,AAAA", "data:image/jpeg;base64,BBBB"]
    )
    text = messages[1]["content"][-1]["text"]
    assert "CLOSE-UPS" in text and "label" in text
    labelled = [
        item.get("text")
        for item in messages[1]["content"]
        if item.get("type") == "text"
    ]
    assert "CANDIDATE 0" in labelled and "CANDIDATE 1" in labelled

    # 带参考图时：第一张是 REFERENCE PRODUCT，候选编号仍从 0 开始
    with_ref = build_detail_pick_messages(
        ["data:image/jpeg;base64,AAAA"], reference_data_url="data:image/jpeg;base64,REF"
    )
    assert with_ref[1]["content"][0]["type"] == "image_url"
    assert with_ref[1]["content"][1]["text"].startswith("REFERENCE PRODUCT")
    assert "SAME product" in str(
        [item.get("text") for item in with_ref[1]["content"] if item.get("type") == "text"][-1]
    )

    assert parse_detail_pick_response(
        '{"items": [{"index": 1, "label": "CUTTING JAWS"}, {"index": 3, "label": "GRIP"}]}',
        4,
    ) == [(1, "CUTTING JAWS"), (3, "GRIP")]
    # 越界/重复/空标签都要丢弃
    assert parse_detail_pick_response(
        '{"items": [{"index": 9, "label": "X"}, {"index": 1, "label": ""}, '
        '{"index": 1, "label": "A"}, {"index": 1, "label": "B"}]}',
        4,
    ) == [(1, "A")]
    assert parse_detail_pick_response("nope", 4) == []


def test_s4_without_cards_falls_back_to_full_bleed() -> None:
    """S4 没有卡片内容时不能再留半屏黑：改满版叠加（S3）。"""
    from wh_local.modules.product_processing.domain.html_composer import (
        build_skeleton_html,
    )

    hero = _photo_bytes(800, color=(40, 40, 40))
    html = build_skeleton_html(
        template="headline_hero",
        skeleton="S4",
        hero=hero,
        headline="RATCHET POWER",
        category_id="hand_tools",
    )
    # S4 的大图卡是 88% 宽 × 50% 高；兜底 S3 是整图铺满。
    assert "height:50%" not in html
    assert "object-fit:cover" in html


def test_reference_score_prefers_white_centered_product() -> None:
    """白底、商品居中不贴边的原始图，应该比整屏深色营销图更适合当参考。"""
    from wh_local.modules.product_processing.service import ProductProcessingService

    white = Image.new("RGB", (600, 600), (255, 255, 255))
    ImageDraw.Draw(white).rectangle((200, 200, 400, 400), fill=(30, 30, 30))
    white_buffer = BytesIO()
    white.save(white_buffer, format="JPEG")
    dark = Image.new("RGB", (600, 600), (25, 25, 25))
    dark_buffer = BytesIO()
    dark.save(dark_buffer, format="JPEG")

    white_score = ProductProcessingService._marketing_reference_score(
        white_buffer.getvalue()
    )
    dark_score = ProductProcessingService._marketing_reference_score(
        dark_buffer.getvalue()
    )
    assert white_score > dark_score


def test_generate_best_gate_filters_rejected_candidates() -> None:
    """本地构图门先淘汰贴边/占满画面的候选，再交给视觉排序。"""
    from wh_local.modules.product_processing.domain.marketing_gen import generate_best

    produced: list[bytes] = []

    def render(prompt: str, refs: list[str]) -> bytes:
        content = _photo_bytes(200, (len(produced) * 40, 20, 20))
        produced.append(content)
        return content

    out = generate_best(
        prompt="x",
        refs=[],
        render=render,
        complete=lambda _messages: "{}",
        count=2,
        gate=lambda content: content == produced[1],
    )

    assert out == produced[1]


def test_pipeline_plan_and_blocks() -> None:
    """分块管线：计划正确、无部位坐标时不生细节块、缺块时版式降级。"""
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose as compose_plan,
        plan_for,
        render_blocks,
    )

    strip = plan_for("feature_strip")
    assert strip.details == 4
    assert plan_for("nope").template == "headline_hero"
    copy = MarketingCopy(headline="4-IN-1", subline="", bullets=["Stripping", "Cutting", "Crimping", "Twisting"])

    calls: list[str] = []

    def fake_render(prompt: str, refs: list[str], count: int = 1) -> bytes:
        calls.append(prompt[:40])
        return _photo_bytes(200, (50, 50, 50))

    blocks = render_blocks(plan=strip, copy=copy, refs=["http://x"], render=fake_render)
    assert blocks["hero"]
    # 没有部位坐标：只生 hero，不再花 4 次调用画注定被丢弃的歪图
    assert blocks["details"] == []
    assert calls and len(calls) == 1
    assert blocks["detail_source"] == "label"
    out = compose_plan(plan=strip, copy=copy, blocks=blocks)
    # 没有部位坐标（label 模式）→ 这张版式不出
    assert out is None

    # 有真实部位坐标（crop）时才出图
    crop_blocks = {
        "hero": _photo_bytes(200),
        "details": [(_photo_bytes(200), "Cutting")] * 4,
        "detail_source": "crop",
    }
    cropped = compose_plan(plan=strip, copy=copy, blocks=crop_blocks)
    assert cropped is not None and Image.open(BytesIO(cropped)).size == (1600, 1600)

    # 缺细节 → 版式降级为 None（不生成残图）
    empty = {"hero": _photo_bytes(200), "details": []}
    assert compose_plan(plan=strip, copy=copy, blocks=empty) is None
    # headline_hero 只要有 hero 就能出
    hero_only = compose_plan(plan=plan_for("headline_hero"), copy=copy, blocks={"hero": _photo_bytes(200), "details": []})
    assert hero_only is not None


def test_copy_messages_carry_subject_and_caution() -> None:
    """文案提示词必须带视觉确认的主体与操作者注意点，避免文案自相矛盾。"""
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_messages,
    )

    text = build_copy_messages(
        "Pliers",
        "tools",
        "icon_grid",
        subject="two-piece pliers",
        caution="must have two handles",
    )[-1]["content"]
    assert "two-piece pliers" in text
    assert "must have two handles" in text
    # 每个版式都有专属 hint，不再全部落到兜底文案
    assert "short feature chips" in text


def test_copy_messages_carry_operator_key_information() -> None:
    """用户填写的「重要信息」必须作为硬事实进文案请求；留空时不注入。"""
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_messages,
    )

    text = build_copy_messages(
        "Bags",
        "apparel_accessories",
        "infographic_hero",
        key_info="加厚帆布，适合通勤",
    )[-1]["content"]
    assert "Operator key information" in text
    assert "加厚帆布，适合通勤" in text
    assert "do not invent anything beyond it" in text

    empty = build_copy_messages(
        "Bags", "apparel_accessories", "infographic_hero", key_info=""
    )[-1]["content"]
    assert "Operator key information" not in empty


def test_copy_messages_forbid_set_language_for_single() -> None:
    """单品文案入口与批量文案入口同口径：禁止套装话术（everything included 等）。"""
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_messages,
    )

    text = build_copy_messages(
        "2-In-1 Balaclava Beanie", "apparel_accessories", "headline_hero"
    )[-1]["content"]
    assert "ONE single product" in text
    assert "everything included" in text  # 禁令里点名的口径词
    assert "Set size:" not in text


def test_single_mode_never_runs_set_counting() -> None:
    """单件精选一律单品口径：标题带 3pcs/set/kit 也不数件数、不出套装文案。

    「标题猜套装」曾把两个模式的逻辑混在一起（单件版式配 N-piece 套装文案），
    用户确认「一律按单品」；真套装走套装精选。用源码守卫钉住批量入口的分流。
    """
    import re
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")
    assert "is_set_mode or self._marketing_title_has_set_cue(title)" not in source, (
        "单件精选不得因标题套装词进入套装逻辑"
    )
    assert re.search(
        r"if is_set_mode:\n(?:[^\n]*\n){0,5}?            set_count = self._marketing_set_count\(",
        source,
    ), "数件数必须由 is_set_mode 门控"


def test_fallback_copy_is_ascii_and_varies_by_variant() -> None:
    """兜底文案：绝不含中文（图上禁中文），不同版式取不同词窗不复读。"""
    from wh_local.modules.product_processing.domain.premium_prompts import fallback_copy

    zh = fallback_copy("新款加厚帆布托特包 大容量")
    assert zh.headline == "Quality Product"

    first = fallback_copy("Heavy Duty Compound Action Wire Cutting Pliers Set", variant=0)
    second = fallback_copy("Heavy Duty Compound Action Wire Cutting Pliers Set", variant=1)
    assert first.headline.isascii() and second.headline.isascii()
    assert first.headline != second.headline
    assert first.bullets == []  # 不编造卖点


def test_copy_parse_rejects_non_ascii_text() -> None:
    """中文防护：中文 headline 拒收走保底；中文 subline/标签只丢该部分/该条。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        parse_detail_pick_response,
    )
    from wh_local.modules.product_processing.domain.premium_prompts import (
        parse_copy_response,
        parse_copy_set_response,
    )

    # 中文 headline：整条拒收（走 ASCII 保底文案），不让中文被画上图
    assert parse_copy_response('{"headline": "超值好货", "subline": "s", "bullets": []}') is None

    ok = parse_copy_response(
        '{"headline": "Cut Clean", "subline": "质量很好", "bullets": ["Sharp Jaw", "好用"]}'
    )
    assert ok is not None
    assert ok.headline == "Cut Clean"
    assert ok.subline == ""
    assert ok.bullets == ["Sharp Jaw"]

    zh_set = parse_copy_set_response(
        '{"copies": ['
        '{"key": "headline_hero", "headline": "超值好货", "subline": "", "bullets": []},'
        '{"key": "icon_grid", "headline": "Grip That Fits", "subline": "", '
        '"bullets": ["好用", "Comfort Grip"]}]}',
        ["headline_hero", "icon_grid"],
    )
    assert "headline_hero" not in zh_set
    assert zh_set["icon_grid"].bullets == ["Comfort Grip"]

    # 中文细节标签：丢该候选，不让中文标签画上卡
    picked = parse_detail_pick_response(
        '{"items": [{"index": 0, "label": "刀口"}, {"index": 1, "label": "Jaw Tip"}]}',
        2,
        limit=4,
    )
    assert picked == [(1, "Jaw Tip")]


def test_generation_guards_keep_hard_rules_and_layout_hint() -> None:
    """生图护栏：长 instructions 不许截掉末尾硬约束；QC 拿布局描述不是代号。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _qc_messages,
        build_prompt,
    )

    # 约束句排在长场景句之后：旧的 300 字符硬截会把它静默切掉
    long_instructions = (
        "scene cue " * 35
        + "do not change the product design, materials, parts or proportions, "
        "and never render any text."
    )
    prompt = build_prompt(
        "headline_hero", "hand_tools", 0, skeleton="S3", instructions=long_instructions
    )
    assert "never render any text" in prompt
    assert "do not change the product design" in prompt

    # QC 提示词要给布局描述（S1 代号模型看不懂，布局检查等于没做）
    messages = _qc_messages(["https://r"], "https://c", "S1")
    text = messages[-1]["content"][-1]["text"]
    assert "photo occupies the top area" in text
    assert "matches the S1" not in text


def test_copy_set_messages_differ_per_template() -> None:
    """差异化文案集：一次请求出多份，标题/卖点互不复读；缺失版式由调用方保底。"""
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_set_messages,
        parse_copy_set_response,
    )

    messages = build_copy_set_messages(
        "Pliers",
        "tools",
        ["headline_hero", "icon_grid"],
        key_info="适合户外",
    )
    text = messages[-1]["content"]
    assert 'key "headline_hero"' in text and 'key "icon_grid"' in text
    assert "must differ from the others" in text
    assert "5 INCH SIZE" in text  # 明确禁止尺寸数字当卖点
    assert "适合户外" in text
    # 单品链接明确禁止套装口径，避免「everything included / sold separately」
    assert "ONE single product" in text
    assert "Set size:" not in text

    parsed = parse_copy_set_response(
        '{"copies": ['
        '{"key": "headline_hero", "headline": "Cut Clean Every Time", "subline": "s", '
        '"bullets": ["Sharp Jaw"]},'
        '{"key": "icon_grid", "headline": "Grip That Fits", "subline": "s", '
        '"bullets": ["Comfort Grip"]},'
        '{"key": "icon_grid", "headline": "dup ignored", "subline": "", "bullets": []}'
        "]}",
        ["headline_hero", "icon_grid", "feature_cards"],
    )
    assert parsed["headline_hero"].headline == "Cut Clean Every Time"
    assert parsed["icon_grid"].headline == "Grip That Fits"
    assert "feature_cards" not in parsed


def test_dedupe_keeps_infographic_hero_alongside_feature_cards() -> None:
    """合并版细节标注与卖点信息图结构不同，可以同批选择。"""
    from wh_local.modules.product_processing.service import _dedupe_card_grid_templates

    result, notes = _dedupe_card_grid_templates(
        ["feature_cards", "infographic_hero", "headline_hero", "icon_grid"]
    )
    assert result == ["feature_cards", "infographic_hero", "headline_hero", "icon_grid"]
    assert notes == []

    # 只有一个卡带型时原样不动
    same, notes = _dedupe_card_grid_templates(
        ["infographic_hero", "infographic_details"]
    )
    assert same == ["infographic_hero", "infographic_details"]
    assert notes == []


def test_dedupe_caps_band_family_at_two() -> None:
    """「照片+底部带」家族同批最多 2 个：第 3 个换不同骨架，避免三胞胎。"""
    from wh_local.modules.product_processing.service import _dedupe_card_grid_templates

    result, notes = _dedupe_card_grid_templates(
        ["feature_cards", "icon_grid", "feature_cards", "headline_hero"]
    )
    assert result[:2] == ["feature_cards", "icon_grid"]
    assert result.count("feature_cards") == 1
    assert result[-1] == "headline_hero"
    assert any("card-grid:feature_cards->" in note for note in notes)

    same, notes = _dedupe_card_grid_templates(["feature_cards", "icon_grid"])
    assert same == ["feature_cards", "icon_grid"]
    assert notes == []


def test_build_prompt_accepts_subject_and_operator_instructions() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import build_prompt

    prompt = build_prompt(
        "headline_hero",
        "hand_tools",
        7,
        subject="two-piece pliers",
        instructions="the handle must have two pieces",
    )
    assert "The product is exactly: two-piece pliers." in prompt
    assert "Follow strictly: the handle must have two pieces." in prompt
    # 未传时保持旧提示词（不注入空约束）
    assert "Follow strictly" not in build_prompt("headline_hero")


def test_infographic_prompt_follows_category_brightness() -> None:
    """auto 默认亮调信息图（不出暗黑环境图）；显式选暗色质感才走暗背景。"""
    from wh_local.modules.product_processing.domain.marketing_gen import build_prompt

    bag = build_prompt("infographic_hero", "apparel_accessories", 7)
    assert "bright uncluttered background" in bag
    assert "dark uncluttered background" not in bag

    # auto 默认明亮：工具类也不再走暗黑工业风
    tool = build_prompt("infographic_hero", "hand_tools", 7)
    assert "bright uncluttered background" in tool
    assert "dark uncluttered background" not in tool

    # 显式选「暗色质感」才出暗背景
    tool_dark = build_prompt("infographic_hero", "hand_tools", 7, style_template="dark")
    assert "dark uncluttered background" in tool_dark


def test_style_template_overrides_category_default_prompt() -> None:
    """共通模板优先于品类：工具选亮色、包袋选暗色都要生效。"""
    from wh_local.modules.product_processing.domain.marketing_gen import build_prompt

    tool_bright = build_prompt(
        "infographic_hero", "hand_tools", style_template="bright"
    )
    assert "bright uncluttered background" in tool_bright

    bag_dark = build_prompt(
        "infographic_hero", "apparel_accessories", style_template="dark"
    )
    assert "dark uncluttered background" in bag_dark


def test_marketing_candidate_rejects_chinese_text(monkeypatch) -> None:
    """营销主图候选里检出中文必须直接淘汰（中文标签常被模型从原图画回来）。"""
    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_verify_candidate = lambda *_a, **_k: True
    monkeypatch.setattr(
        ocr_gate, "detect_chinese_boxes", lambda _c: [(0, 0, 10, 10)]
    )
    notes: list[str] = []
    assert service._marketing_candidate_is_clean(b"img", ["ref"], "S1", notes) is False
    assert "marketing:qc:chinese-text" in notes

    monkeypatch.setattr(ocr_gate, "detect_chinese_boxes", lambda _c: [])
    notes.clear()
    assert service._marketing_candidate_is_clean(b"img", ["ref"], "S1", notes) is True


def test_marketing_detail_images_erase_chinese_and_keep_good_crop(monkeypatch) -> None:
    """原图局部带中文时先本地擦字：擦干净就保留这张好图，不直接丢掉。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": [{"index": 0, "label": "SIDE POCKET"}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    calls = {"count": 0}

    def _boxes(_content):
        calls["count"] += 1
        return [(0, 0, 10, 10)] if calls["count"] == 1 else []

    monkeypatch.setattr(ocr_gate, "detect_chinese_boxes", _boxes)
    monkeypatch.setattr(ocr_gate, "recognize_text", lambda _c: [])
    monkeypatch.setattr(
        ocr_gate, "erase_chinese_text", lambda content: (_photo_bytes(300), 1)
    )
    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _v: _photo_bytes(400)
    notes: list[str] = []
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert len(images) == 1
    assert "marketing:detail:chinese-erased:1" in notes


def test_marketing_detail_images_drop_crop_when_chinese_remains(monkeypatch) -> None:
    """擦完仍检出中文：这张细节卡必须丢弃，宁可不放。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": [{"index": 0, "label": "SIDE POCKET"}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    monkeypatch.setattr(
        ocr_gate, "detect_chinese_boxes", lambda _c: [(0, 0, 10, 10)]
    )
    monkeypatch.setattr(ocr_gate, "recognize_text", lambda _c: [])
    monkeypatch.setattr(ocr_gate, "erase_chinese_text", lambda content: (content, 0))
    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _v: _photo_bytes(400)
    notes: list[str] = []
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert images == []
    assert "marketing:detail:chinese-skip:1" in notes


def test_detail_styled_prompt_pins_part_and_forbids_text() -> None:
    """同风格特写提示词：部位来自真实裁切标签、场景光线跟随主图、禁画字。"""
    from wh_local.modules.product_processing.domain.detail_specs import (
        build_detail_styled_prompt,
    )

    prompt = build_detail_styled_prompt(
        "Jaw Tip", "Dark industrial studio: black steel surface, soft rim light"
    )
    assert "the Jaw Tip" in prompt
    assert "same scene, surface and lighting mood" in prompt
    assert "keep the exact product design" in prompt
    assert "No text, no watermark, no logos" in prompt
    # 人物口径按模式：单件（全局「可出人、不露脸」）vs 套装（禁人物）
    assert "No people, no models" in prompt
    relaxed = build_detail_styled_prompt("Jaw Tip", allow_people=True)
    assert "no visible face" in relaxed and "No people, no models" not in relaxed


def test_detail_photo_prompt_and_scene_contract() -> None:
    """详情图（2026-12-03 改版）：描述→画面指令；生图零附加文字、可出人不露脸。"""
    from wh_local.modules.product_processing.domain.detail_specs import (
        build_detail_photo_prompt,
        build_detail_photo_qc_messages,
        build_detail_scene_messages,
        parse_detail_scene_response,
    )

    messages = build_detail_scene_messages(
        "Cap", "- solid black fabric\n- outdoor use", "apparel"
    )
    scene_text = messages[-1]["content"]
    assert "at most 3 selling points" in scene_text
    assert "collage" in scene_text  # 单一场景，不拼贴
    assert parse_detail_scene_response("```\nA cap on a cafe table.\n```") == (
        "A cap on a cafe table."
    )
    assert parse_detail_scene_response('{"x": 1}') == ""

    prompt = build_detail_photo_prompt("A cap on a cafe table with a backpack nearby.")
    assert "no visible face" in prompt
    assert "Absolutely no added text" in prompt

    qc = build_detail_photo_qc_messages(
        "data:image/jpeg;base64,AA", "data:image/jpeg;base64,BB"
    )[1]["content"][-1]["text"]
    assert "no added text" in qc and "no visible face" in qc


def test_person_usage_prompt_contract_and_budget_cap() -> None:
    """人物使用图:强制真实使用 + 允许露脸 + 美国黑人/白人 + 零附加文字。"""
    from wh_local.modules.product_processing.domain.detail_specs import (
        build_person_usage_prompt,
    )
    from wh_local.modules.product_processing.domain.image_budget import (
        IMAGE_UNIT_YUAN,
        MARKETING_IMAGE_BUDGET,
    )

    assert IMAGE_UNIT_YUAN == 0.015
    assert MARKETING_IMAGE_BUDGET == 20

    prompt = build_person_usage_prompt(
        {
            "place": "a workshop bench",
            "action": "cutting a steel wire rope",
            "on_person": "both gloved hands",
        }
    )
    assert "a workshop bench" in prompt
    assert "cutting a steel wire rope" in prompt
    assert "being used by a person" in prompt
    assert "must NOT be visible" in prompt
    assert "Absolutely no added text" in prompt
    # 美国市场口径：不露脸不变，但露出的皮肤/发色必须是美国黑人/白人，不能照抄参考图模特。
    assert "Black American woman" in prompt
    assert "US market" in prompt
    assert "NOT the model" in prompt
    assert "not copy the reference person" in prompt
    assert "skin tone" in prompt
    # 没有 usage_scene 时也要有可画的通用使用场景，不能退化成纯商品图。
    fallback = build_person_usage_prompt({})
    assert "being used by a person" in fallback


def test_person_usage_ethnicity_and_no_face_policy() -> None:
    """人物图黑白交替；不露脸口径不变，靠皮肤/发色表达人种，质检仍禁露脸。"""
    from wh_local.modules.product_processing.domain.detail_specs import (
        build_detail_photo_qc_messages,
        build_person_usage_prompt,
    )

    black = build_person_usage_prompt({}, ethnicity="black")
    white = build_person_usage_prompt({}, ethnicity="white")
    assert "Black American woman" in black and "White American woman" in white
    assert "deep brown skin" in black and "fair to light skin" in white
    assert "must NOT be visible" in black and "must NOT be visible" in white
    assert "never Asian" in black and "never Asian" in white

    qc = build_detail_photo_qc_messages(
        "data:image/jpeg;base64,AA", "data:image/jpeg;base64,BB"
    )[1]["content"][-1]["text"]
    assert "no visible face" in qc


def test_marketing_style_detail_redraws_and_falls_back(monkeypatch) -> None:
    """AI 重绘同风格特写：合格就用；换色/重绘失败就回退原图裁切。"""
    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline

    service = object.__new__(service_module.ProductProcessingService)
    service._media_processor = lambda: object()

    class _Result:
        content = _photo_bytes(300)

    service._marketing_render = lambda *_args, **_kwargs: _Result()
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    notes: list[str] = []
    out = service._marketing_style_detail(_photo_bytes(200), "Jaw Tip", ai_notes=notes)
    assert out == _photo_bytes(300)

    # 换色/换件：重绘图多数主体色块在真实裁切里找不到近色 → 回退
    monkeypatch.setattr(
        service_module.ProductProcessingService,
        "_marketing_subject_rgb_blocks",
        lambda _self, content: [(10.0, 10.0, 10.0)] * 9
        if content == _photo_bytes(200)
        else [(200.0, 200.0, 200.0)] * 9,
    )
    assert service._marketing_style_detail(_photo_bytes(200), "Jaw Tip") == b""

    # 重绘抛异常 → 回退
    monkeypatch.undo()
    service._marketing_render = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("boom")
    )
    assert service._marketing_style_detail(_photo_bytes(200), "Jaw Tip") == b""


def test_marketing_detail_images_use_styled_or_fall_back(monkeypatch) -> None:
    """细节小图：重绘成功用重绘图，失败回退原图裁切；日志可区分两者。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": [{"index": 0, "label": "JAW TIP"}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    monkeypatch.setattr(ocr_gate, "detect_chinese_boxes", lambda _c: [])
    monkeypatch.setattr(ocr_gate, "recognize_text", lambda _c: [])
    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _v: _photo_bytes(400)

    styled = _photo_bytes(300)
    service._marketing_style_detail = lambda *_args, **_kwargs: styled
    notes: list[str] = []
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert [content for content, _label in images] == [styled]
    assert "marketing:detail:styled:1" in notes

    service._marketing_style_detail = lambda *_args, **_kwargs: b""
    notes.clear()
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert len(images) == 1 and images[0][0] != b""
    assert images[0][1] == "JAW TIP"
    assert "marketing:detail:style-fallback:1" in notes


def test_detail_images_allow_people_only_in_single_mode(monkeypatch) -> None:
    """单件细节卡允许模特（真实裁切直接用、不重绘）；套装仍去人重绘，重绘带人弃卡。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": [{"index": 0, "label": "WORN HOOD"}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    monkeypatch.setattr(ocr_gate, "detect_chinese_boxes", lambda _c: [])
    monkeypatch.setattr(ocr_gate, "recognize_text", lambda _c: [])
    monkeypatch.setattr(
        service_module.ProductProcessingService,
        "_marketing_crop_skin_ratio",
        lambda _self, _content: 0.5,
    )
    styled_calls: list[str] = []
    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _v: _photo_bytes(400)
    service._marketing_has_person_vision = lambda *_args, **_kwargs: True

    def _styled(_crop, label, **_kwargs):
        styled_calls.append(label)
        return b""

    service._marketing_style_detail = _styled

    # 单件：带人裁切直接用真实像素，不触发重绘、不产生 skin-skip
    notes: list[str] = []
    images = service._marketing_detail_images(
        ["https://x/a.jpg"], ai_notes=notes, allow_people=True
    )
    assert len(images) == 1 and images[0][1] == "WORN HOOD"
    assert styled_calls == []
    assert not any(note.startswith("marketing:detail:skin-skip") for note in notes)

    # 套装：带人裁切必须重绘去人；重绘失败直接弃卡（不退带人原图）
    notes.clear()
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert images == []
    assert styled_calls == ["WORN HOOD"]
    assert "marketing:detail:skin-skip:1" in notes


def test_palette_mismatch_uses_block_coverage() -> None:
    """多色商品的不同部位不误杀；整件换色才拦；信息不足不误杀。"""
    from wh_local.modules.product_processing.service import (
        ProductProcessingService as S,
    )

    bicolor = [(200.0, 60.0, 50.0)] * 5 + [(40.0, 40.0, 44.0)] * 4
    # 黑刀口近景（多数块是黑）在红+黑的参考里都有近色 → 通过
    black_part = [(45.0, 44.0, 48.0)] * 9
    assert S._marketing_palette_mismatch(black_part, bicolor, 118.0) is False
    # 红柄近景同样通过
    red_part = [(195.0, 65.0, 55.0)] * 9
    assert S._marketing_palette_mismatch(red_part, bicolor, 118.0) is False
    # 整件换色（米白件 vs 红黑参考）：多数块找不到近色 → 拦
    ivory_part = [(235.0, 228.0, 210.0)] * 9
    assert S._marketing_palette_mismatch(ivory_part, bicolor, 118.0) is True
    # 采不出色块时不误杀
    assert S._marketing_palette_mismatch([], bicolor, 118.0) is False
    assert S._marketing_palette_mismatch(black_part, [], 118.0) is False


def test_palette_mismatch_require_all_rejects_foreign_color_block() -> None:
    """整图级筛选（挑参考图/挑细节图）要求所有色块都能在参考里找到近色。"""
    from wh_local.modules.product_processing.service import (
        ProductProcessingService as S,
    )

    reference = [(200.0, 60.0, 50.0)] * 8 + [(40.0, 40.0, 44.0)]
    candidate = [(200.0, 60.0, 50.0)] * 8 + [(0.0, 0.0, 255.0)]
    # 默认半数规则会放过一个异色块（白底背景让多数块天然匹配）
    assert S._marketing_palette_mismatch(candidate, reference, 118.0) is False
    # 整图级筛选必须拦住
    assert (
        S._marketing_palette_mismatch(candidate, reference, 118.0, require_all=True)
        is True
    )


def test_marketing_detail_images_drop_text_heavy_diagram(monkeypatch) -> None:
    """规格示意图/吊牌图表（文字密集）必须被本地拦掉，不进细节卡。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.infrastructure import ocr_gate

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": [{"index": 0, "label": "SPEC CHART"}]}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline, "_product_bbox_ratios", lambda _c: (0.2, 0.2, 0.8, 0.8)
    )
    monkeypatch.setattr(ocr_gate, "detect_chinese_boxes", lambda _c: [])
    monkeypatch.setattr(
        ocr_gate,
        "recognize_text",
        lambda _c: ["SPEC SHEET", "Model A-200", "Rated 8 inch", "www.example.com", "SKU 12345"],
    )
    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _v: _photo_bytes(400)
    service._marketing_style_detail = lambda *_a, **_k: b""
    notes: list[str] = []
    images = service._marketing_detail_images(["https://x/a.jpg"], ai_notes=notes)
    assert images == []
    assert "marketing:detail:text-skip:1" in notes


def test_skeleton_photo_cards_never_fabricate_without_details() -> None:
    """照片卡版式没有真实细节图就整版降级，绝不拿图标+短词硬凑空卡。"""
    from wh_local.modules.product_processing.domain.html_composer import (
        _skeleton_items,
        _promo_tagline,
    )

    style, items = _skeleton_items(
        "feature_cards", ["A", "B", "C", "D"], "sub", [], [], 4
    )
    assert style == "cards"
    assert items == []

    style, items = _skeleton_items(
        "feature_cards", ["A", "B", "C", "D"], "sub",
        [(b"img1", "Jaw Tip"), (b"img2", "Grip")], [], 4,
    )
    assert len(items) == 2 and items[0]["thumb"] == b"img1"

    # 底条不复读副标题（副标题已在标题区出现）
    assert _promo_tagline([], "Fits in your pocket") == "PRECISION BUILT · EVERYDAY RELIABLE"
    assert "POCKET" not in _promo_tagline([], "Fits in your pocket")


def test_pose_plan_rotates_orientation_and_can_be_disabled() -> None:
    from wh_local.modules.product_processing.domain.marketing_poses import (
        pose_for,
        pose_rule,
    )

    poses = [pose_for(index) for index in range(4)]
    # 前 4 个输出位拿到 4 种不同朝向，避免一批图全是同一个姿势
    assert poses[0] == "upright"
    assert len(set(poses)) == 4
    # 关闭多角度：所有位统一正向
    assert all(pose_for(index, enabled=False) == "upright" for index in range(4))
    assert "tilted about 30 degrees" in pose_rule("tilt_right")
    # 套装要求所有件一起按同一朝向摆放
    assert "All 3 pieces" in pose_rule("diagonal", set_count=3)


def test_build_prompt_injects_pose_rule_but_not_for_white_main() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import build_prompt

    prompt = build_prompt("headline_hero", pose="diagonal")
    assert "laid diagonally" in prompt
    assert "Re-stage it even if the reference image shows a different pose." in prompt
    assert "laid diagonally" not in build_prompt("headline_hero")
    # 白底主图始终正向：即使误传 pose 也不注入朝向约束
    assert "Re-stage" not in build_prompt("white_main", pose="diagonal")


def test_white_main_uses_single_candidate_but_layouts_use_two() -> None:
    """白底主图是工具图：1 张即可；版式图 2 张候选择优（省钱，Pro 补救通道兜底）。"""
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        plan_for,
        render_blocks,
    )

    counts: list[int] = []

    def fake_render(_prompt: str, _refs: list[str], count: int = 1) -> bytes:
        counts.append(count)
        return _photo_bytes(200)

    render_blocks(
        plan=plan_for("white_main"),
        copy=MarketingCopy(headline="TOUGH"),
        refs=["https://img.example/a.jpg"],
        render=fake_render,
    )
    assert counts == [1]

    counts.clear()
    render_blocks(
        plan=plan_for("headline_hero"),
        copy=MarketingCopy(headline="TOUGH"),
        refs=["https://img.example/a.jpg"],
        render=fake_render,
    )
    assert counts == [2]


def test_marketing_images_generate_copy_once_and_forward_constraints(monkeypatch) -> None:
    """每商品只调用一次差异化文案集（不是每版式一次），并把主体/注意点透传到生图层。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return "{}"

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)

    service = object.__new__(service_module.ProductProcessingService)
    import threading

    service._reference_layout_lock = threading.Lock()
    service._reference_layout_cache = {}
    copy_calls: list[tuple] = []
    forwarded: list[dict] = []

    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._media_processor = lambda: object()
    service._marketing_category_id = lambda **_kwargs: "general"
    service._translate_combo_prompt = lambda text: {
        "把手必须是两只": "the handle must have two pieces",
        "适合户外": "suitable for outdoor use",
    }.get(str(text or "").strip(), str(text or "").strip())

    def fake_copy_set(
        title,
        category,
        templates,
        *,
        subject="",
        caution="",
        key_info="",
        bullet_count=6,
        set_count=1,
        set_pieces=(),
    ):
        copy_calls.append((tuple(templates), subject, caution, bullet_count, key_info))
        return {
            key: MarketingCopy(headline=f"TOUGH {key}", subline="", bullets=["A"])
            for key in templates
        }

    service._marketing_copy_set = fake_copy_set
    service._persist_media_for_preview = lambda _parts, *_args, **_kwargs: ["preview://x"]

    def fake_render_blocks(**kwargs):
        forwarded.append(kwargs)
        return {"hero": b"hero", "details": [], "detail_source": "label"}

    monkeypatch.setattr(pipeline, "render_blocks", fake_render_blocks)
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"jpeg")
    # 白底主图优先本地派生：模拟抠图成功，不应再触发专用白底生成。
    from io import BytesIO as _BytesIO

    from PIL import Image as _Image

    from wh_local.modules.product_processing.domain import dimension_source_reuse

    white_buffer = _BytesIO()
    _Image.new("RGB", (800, 800), (255, 255, 255)).save(white_buffer, format="JPEG")
    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda *_args, **_kwargs: white_buffer.getvalue(),
    )
    notes: list[str] = []

    values, white_main = service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero", "icon_grid"],
        vision_subject="two-piece pliers",
        caution="把手必须是两只",
        ai_notes=notes,
    )

    assert len(copy_calls) == 1, "文案集必须每商品一次，而不是每版式一次"
    assert copy_calls[0][1] == "two-piece pliers"
    assert copy_calls[0][2] == "把手必须是两只"
    # 只有 2 个版式；白底主图由本地抠图派生，不再多一次生图
    assert len(forwarded) == 2
    # 2026-12-04 口径：hero 一律 1 张（1×4），不再固定 2 张候选；质量兜底改成
    # 「质检不过再补画 1 张」。
    assert all(item["plan"].candidates == 1 for item in forwarded)
    assert all(item["subject"] == "two-piece pliers" for item in forwarded)
    assert all(item["instructions"] == "the handle must have two pieces" for item in forwarded)
    # 每个版式拿到自己的差异化文案（标题互不相同，不再复读同一份）
    assert [item["copy"].headline for item in forwarded] == [
        "TOUGH headline_hero",
        "TOUGH icon_grid",
    ]
    # 同一商品的多个模板要拿到不同结构
    skeletons = [item.get("skeleton") for item in forwarded]
    assert len(set(skeletons)) == 2
    assert len(values) == 2
    assert white_main == "preview://x"
    assert "marketing:white-main:local-cutout" in notes
    # 多角度默认开启：两个版式拿到不同朝向（第 1 位正向，第 2 位右倾）
    assert [item.get("pose") for item in forwarded] == ["upright", "tilt_right"]

    # 多张候选参考图时，每个版式换一张首图（主参考仍带上保真）
    service._marketing_pick_references = (
        lambda _values, **_kwargs: [
            "https://img.example/a.jpg",
            "https://img.example/b.jpg",
        ]
    )
    forwarded.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero", "icon_grid"],
        ai_notes=notes,
    )
    assert [item.get("refs") for item in forwarded] == [
        ["https://img.example/a.jpg"],
        ["https://img.example/b.jpg", "https://img.example/a.jpg"],
    ]

    forwarded.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero", "icon_grid"],
        pose_variety=False,
        ai_notes=notes,
    )
    # 关闭多角度：不注入朝向，参考图也不做轮换，行为回到旧版
    assert [item.get("pose") for item in forwarded] == ["", ""]
    assert all(
        item.get("refs") == ["https://img.example/a.jpg", "https://img.example/b.jpg"]
        for item in forwarded
    )

    # 用户「重要信息」：原文进文案（由模型翻英文），译文只作为场景/氛围进生图提示词。
    forwarded.clear()
    copy_calls.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        key_info="适合户外",
        ai_notes=notes,
    )
    assert copy_calls[0][4] == "适合户外"
    instruction = forwarded[0]["instructions"]
    assert "Operator key information: suitable for outdoor use." in instruction
    assert "never render any text" in instruction

    # 纯白模板不注入场景句（「纯白背景」与「按场景画」自相矛盾，会把白底带跑）
    forwarded.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        key_info="适合户外",
        style_template="white",
        ai_notes=notes,
    )
    assert "Operator key information" not in forwarded[0]["instructions"]

    # 标准档省钱：版式 hero 只出 1 张候选（最高档才二选一）
    forwarded.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        image_tier="standard",
        ai_notes=notes,
    )
    assert forwarded[0]["plan"].candidates == 1


def _multi_item_source_bytes() -> bytes:
    image = Image.new("RGB", (800, 800), (238, 238, 238))
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 360, 360), fill=(40, 40, 40))
    draw.rectangle((420, 420, 760, 760), fill=(60, 60, 60))
    draw.rectangle((420, 40, 760, 360), fill=(90, 90, 90))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def _multi_item_service(monkeypatch, *, hero: bytes = b"hero", composed: bytes | None = b"jpeg"):
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return "{}"

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    service = object.__new__(service_module.ProductProcessingService)
    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._marketing_reference_bytes = lambda _value: _multi_item_source_bytes()
    service._marketing_white_main_from_bytes = lambda _content, **_kwargs: b"local-white"
    persisted: list[str] = []

    def fake_persist(_parts, *_args, **_kwargs):
        persisted.append("white")
        return [f"preview://extra-{len(persisted)}"]

    service._persist_media_for_preview = fake_persist
    monkeypatch.setattr(pipeline, "render_blocks", lambda **_kwargs: {"hero": hero, "details": []})
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: composed)
    return service, persisted


def _extra_items(count: int) -> list[dict]:
    boxes = [
        [0.05, 0.05, 0.45, 0.45],
        [0.50, 0.50, 0.92, 0.92],
        [0.50, 0.05, 0.92, 0.45],
        [0.05, 0.55, 0.45, 0.95],
        [0.55, 0.55, 0.95, 0.95],
    ]
    return [
        {"name": f"item {index + 1}", "bbox": boxes[index], "primary": index == 0}
        for index in range(count)
    ]


def test_extra_white_mains_generate_one_per_non_primary_item(monkeypatch) -> None:
    """主图识别出多件时：主物品之外每件各一张，且最多 3 张。"""
    service, persisted = _multi_item_service(monkeypatch)
    notes: list[str] = []

    paths = service._marketing_extra_white_mains(
        task_id=1,
        draft_id=2,
        workspace_id="local",
        distinct_items=_extra_items(5),
        item_source_url="https://img.example/a.jpg",
        tier="highest",
        category_id="",
        category_seed=0,
        render=lambda *_args, **_kwargs: b"ai-hero",
        ai_notes=notes,
        mode="single",
    )

    assert len(paths) == 3
    assert len(persisted) == 3
    assert "marketing:white-main:extra:count:3" in notes


def test_extra_white_mains_are_skipped_in_set_mode(monkeypatch) -> None:
    service, persisted = _multi_item_service(monkeypatch)

    paths = service._marketing_extra_white_mains(
        task_id=1,
        draft_id=2,
        workspace_id="local",
        distinct_items=_extra_items(2),
        item_source_url="https://img.example/a.jpg",
        tier="highest",
        category_id="",
        category_seed=0,
        render=lambda *_args, **_kwargs: b"ai-hero",
        ai_notes=[],
        mode="set",
    )

    assert paths == []
    assert persisted == []


def test_extra_white_mains_fall_back_to_local_cutout(monkeypatch) -> None:
    """AI 构图失败时退回本地抠白底，不能因为单件失败丢图或阻断主流程。"""
    service, persisted = _multi_item_service(monkeypatch, hero=b"", composed=None)
    notes: list[str] = []

    paths = service._marketing_extra_white_mains(
        task_id=1,
        draft_id=2,
        workspace_id="local",
        distinct_items=_extra_items(2),
        item_source_url="https://img.example/a.jpg",
        tier="highest",
        category_id="",
        category_seed=0,
        render=lambda *_args, **_kwargs: b"",
        ai_notes=notes,
        mode="single",
    )

    assert len(paths) == 1
    assert len(persisted) == 1
    assert "marketing:white-main:extra:1:ok" in notes


def test_marketing_reference_color_prefers_main_and_drops_other_colors() -> None:
    """主图优先：同色系候选保留，异色候选不参与参考图挑选。"""
    from wh_local.modules.product_processing.service import ProductProcessingService

    service = object.__new__(ProductProcessingService)
    service._marketing_reference_bytes = lambda value: str(value).encode()
    service._marketing_subject_rgb_blocks = lambda content: (
        [(220.0, 30.0, 30.0)] * 9
        if b"red" in content
        else ([(20.0, 20.0, 20.0)] * 9 if b"black" in content else [])
    )

    kept = service._marketing_filter_same_color(
        ["https://img.example/red-a.jpg", "https://img.example/black-b.jpg", "https://img.example/red-c.jpg"],
        [(220.0, 30.0, 30.0)] * 9,
        {},
    )

    assert kept == ["https://img.example/red-a.jpg", "https://img.example/red-c.jpg"]


def test_marketing_majority_sku_images_picks_most_common_color() -> None:
    """主图不可用时的兜底：SKU 数最多的颜色优先，同色不同尺码累计票数。"""
    from wh_local.modules.product_processing.service import ProductProcessingService

    variants = [
        {"attributes": {"颜色": "红色"}, "image_url": "https://img.example/red-1.jpg"},
        {"attributes": {"颜色": "红色"}, "image_url": "https://img.example/red-2.jpg"},
        {"attributes": {"颜色": "红色"}, "image_url": "https://img.example/red-2.jpg"},
        {"attributes": {"颜色": "黑色"}, "image_url": "https://img.example/black-1.jpg"},
        {"attributes": {"颜色": "黑色"}, "image_url": "https://img.example/black-2.jpg"},
    ]

    assert ProductProcessingService._marketing_majority_sku_images(variants) == [
        "https://img.example/red-1.jpg",
        "https://img.example/red-2.jpg",
    ]
    assert ProductProcessingService._marketing_majority_sku_images([]) == []
    assert ProductProcessingService._marketing_majority_sku_images(
        [{"attributes": {"规格": "均码"}, "image_url": "https://img.example/spec.jpg"}]
    ) == []


def test_default_task_concurrency_is_three(monkeypatch) -> None:
    from wh_local.modules.product_processing import service as service_module

    monkeypatch.delenv("WH_PRODUCT_MAX_CONCURRENT_TASKS", raising=False)
    assert service_module._max_concurrent_tasks() == 3
    monkeypatch.setenv("WH_PRODUCT_MAX_CONCURRENT_TASKS", "1")
    assert service_module._max_concurrent_tasks() == 1
    monkeypatch.setenv("WH_PRODUCT_MAX_CONCURRENT_TASKS", "99")
    assert service_module._max_concurrent_tasks() == 8


def test_set_mode_counts_pieces_without_title_cue_and_overrides_hero(monkeypatch) -> None:
    """套装模式：标题无套件词也强制数件数，并把本地合成 hero 接进 render_blocks。"""
    import threading

    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import dimension_source_reuse
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    ark_messages: list[str] = []

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, messages, *_args, **_kwargs) -> str:
            ark_messages.append(str(messages))
            return (
                '{"count": 3, "pieces": ["Long Nose Pliers", '
                '"Diagonal Cutters", "Combination Pliers"]}'
            )

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    from PIL import Image

    monkeypatch.setattr(
        dimension_source_reuse,
        "_subject_mask",
        lambda *_args, **_kwargs: Image.new("L", (400, 400), 255),
    )
    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda *_args, **_kwargs: _photo_bytes(800, (255, 255, 255)),
    )

    service = object.__new__(service_module.ProductProcessingService)
    service._reference_layout_lock = threading.Lock()
    service._reference_layout_cache = {}
    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._media_processor = lambda: object()
    service._marketing_category_id = lambda **_kwargs: "general"
    service._translate_combo_prompt = lambda text: str(text or "")
    service._marketing_reference_bytes = lambda _value: _photo_bytes(400)
    service._persist_media_for_preview = lambda _parts, *_args, **_kwargs: ["preview://x"]

    def fake_pick(values, **kwargs):
        # 注意：空 dict 是 falsy，不能写 `kwargs.get("bytes_cache") or {}`，
        # 否则缓存被塞进临时 dict，主流程读到的 reference_bytes 永远是空。
        cache = kwargs.get("bytes_cache")
        if cache is None:
            cache = {}
        picked = [str(value) for value in values if str(value or "").strip()][:1]
        for value in picked:
            cache[value] = _photo_bytes(400)
        return picked

    service._marketing_pick_references = fake_pick

    copy_set_counts: list[int] = []
    copy_set_pieces: list[list[str]] = []

    def fake_copy_set(
        title,
        category,
        templates,
        *,
        subject="",
        caution="",
        key_info="",
        bullet_count=6,
        set_count=1,
        set_pieces=(),
    ):
        copy_set_counts.append(set_count)
        copy_set_pieces.append(list(set_pieces))
        return {
            key: MarketingCopy(headline=f"TOUGH {key}", subline="", bullets=["A"])
            for key in templates
        }

    service._marketing_copy_set = fake_copy_set
    forwarded: list[dict] = []

    def fake_render_blocks(**kwargs):
        forwarded.append(kwargs)
        return {"hero": b"hero", "details": [], "detail_source": "label"}

    monkeypatch.setattr(pipeline, "render_blocks", fake_render_blocks)
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"jpeg")
    notes: list[str] = []

    # 标题「Pliers」没有任何套件线索，但用户从套装入口进（mode="set"）：
    # 必须数件数、必须接本地合成 hero。
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        ai_notes=notes,
        mode="set",
    )
    assert forwarded[0]["hero_override"], "套装模式必须接本地合成 hero"
    assert forwarded[0]["set_count"] == 3
    assert copy_set_counts == [3]
    # 件名要进文案：前几条短词就是套件清单（用户一眼看到套里有什么）。
    assert copy_set_pieces == [
        ["Long Nose Pliers", "Diagonal Cutters", "Combination Pliers"]
    ]
    assert "marketing:set-count:3" in notes
    assert "marketing:set-pieces:" in " ".join(notes)
    # 合成成功必须留痕；静默回退 AI hero 会写 fallback-ai，便于排查件数问题。
    assert "marketing:set-hero:local" in notes
    assert any("Count the separate" in text for text in ark_messages), "必须真的数件数"

    # 对照组：不传 mode，行为与旧版一致——不数件数、不合成 hero、文案 set_count=1。
    forwarded.clear()
    copy_set_counts.clear()
    copy_set_pieces.clear()
    ark_messages.clear()
    notes.clear()
    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        ai_notes=notes,
    )
    assert not forwarded[0]["hero_override"]
    assert forwarded[0]["set_count"] == 1
    assert copy_set_counts == [1]
    assert copy_set_pieces == [[]], "单件模式不得点名件清单"
    assert not any("Count the separate" in text for text in ark_messages)


def test_marketing_detail_images_fallback_crop_when_all_rejected(monkeypatch) -> None:
    """细节候选全被闸门拦掉时从参考图商品区域切段兜底。

    实测任务 #93：多色款被颜色闸全拦（color-skip:3）、文字图被文字闸全拦，
    两个商品的细节卡都是 0 张，四张营销图一张小图都没有。
    """
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"items": []}'  # 视觉一个合格近景都没挑到

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    monkeypatch.setattr(
        marketing_pipeline,
        "_product_bbox_ratios",
        lambda _content: (0.2, 0.15, 0.8, 0.85),
    )

    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_reference_bytes = lambda _value: _photo_bytes(800)
    service._marketing_reference_data_url = lambda _content: "data:image/jpeg;base64,AA"
    notes: list[str] = []

    images = service._marketing_detail_images(
        ["https://img.example/a.jpg"],
        reference_bytes=_photo_bytes(800),
        ai_notes=notes,
    )

    assert images, "全部候选被拦时必须从参考图切段兜底，不能一张小图都不给"
    assert any(
        note.startswith("marketing:detail:fallback-crop:") for note in notes
    ), "兜底必须留痕"
    # 兜底标签是中性 Detail N，不编造部位名
    assert all(str(label).startswith("Detail") for _content, label in images)

    # 单件：兜底裁切也必须走 AI 同风格重绘（细节卡要 AI 图），失败才回退原像素。
    styled_bytes = _photo_bytes(300)
    service._marketing_style_detail = lambda *_args, **_kwargs: styled_bytes
    styled_notes: list[str] = []
    styled_images = service._marketing_detail_images(
        ["https://img.example/a.jpg"],
        reference_bytes=_photo_bytes(800),
        ai_notes=styled_notes,
        allow_people=True,
    )
    assert styled_images and all(
        content == styled_bytes for content, _label in styled_images
    )
    assert any(
        note.startswith("marketing:detail:fallback-styled:") for note in styled_notes
    ), "单件兜底重绘必须留痕"

    # 源图太小（360px）切出的碎图必须丢弃：糊成色块不如没有小图。
    small_notes: list[str] = []
    service._marketing_reference_bytes = lambda _value: _photo_bytes(360)
    small_images = service._marketing_detail_images(
        ["https://img.example/a.jpg"],
        reference_bytes=_photo_bytes(360),
        ai_notes=small_notes,
    )
    assert small_images == [], "小于最小边的糊图不得充数"
    assert "marketing:detail:none" in small_notes


def test_qc_correction_prompt_targets_specific_issues() -> None:
    """QC 反馈重画：把具体报错拼进提示词，点名禁止比泛泛说保真有效。"""
    from wh_local.modules.product_processing.service import (
        _last_qc_issues,
        _qc_correction_prompt,
    )

    # 从 ai_notes 提取 issue
    notes = [
        "marketing:category:hand_tools",
        "marketing:qc:hero-failed:Added pearl chain not in reference|Wrong colour: black bag shown as brown",
    ]
    issues = _last_qc_issues(notes)
    assert len(issues) == 2
    assert "pearl chain" in issues[0]

    # 修正提示词包含具体 issue
    correction = _qc_correction_prompt(issues)
    assert "pearl chain" in correction
    assert "black bag shown as brown" in correction
    assert "CRITICAL CORRECTIONS" in correction

    # 无 issue 时给通用修正
    generic = _qc_correction_prompt([])
    assert "Do NOT add any accessories" in generic
    assert "colour exactly" in generic

    # 无 ai_notes 时返回空
    assert _last_qc_issues(None) == []
    assert _last_qc_issues(["unrelated:note"]) == []


def test_pro_404_triggers_circuit_break(monkeypatch) -> None:
    """HTTP 404 必须熔断 Pro：同商品后续候选不再重复升档拿 404。"""
    from wh_local.modules.product_processing.service import _pro_unavailable_error

    assert _pro_unavailable_error(RuntimeError("provider returned HTTP 404")) is True
    assert _pro_unavailable_error(RuntimeError("model not found")) is True
    assert _pro_unavailable_error(RuntimeError("content policy violation")) is False


def test_set_mode_degrades_to_single_when_vision_says_one(monkeypatch) -> None:
    """套装入口跑单件商品：视觉数出 1 件必须降级为单件，绝不硬合成套装 hero。

    实测事故：详情展示图里多把工具摆拍，被数成 5 件套，合成 hero 只有 3 把，
    整批 QC 全失败但图被保留——用户看到一堆废图。
    """
    import threading

    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import dimension_source_reuse
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"count": 1, "pieces": []}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("视觉确认单件时不得合成套装 hero")

    monkeypatch.setattr(
        dimension_source_reuse, "clean_product_canvas",
        lambda *_args, **_kwargs: _photo_bytes(800, (255, 255, 255)),
    )

    service = object.__new__(service_module.ProductProcessingService)
    service._reference_layout_lock = threading.Lock()
    service._reference_layout_cache = {}
    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._media_processor = lambda: object()
    service._marketing_category_id = lambda **_kwargs: "hand_tools"
    service._translate_combo_prompt = lambda text: str(text or "")
    service._marketing_reference_bytes = lambda _value: _photo_bytes(400)
    service._persist_media_for_preview = lambda _parts, *_args, **_kwargs: ["preview://x"]

    def fake_pick(values, **kwargs):
        cache = kwargs.get("bytes_cache")
        if cache is None:
            cache = {}
        picked = [str(value) for value in values if str(value or "").strip()][:1]
        for value in picked:
            cache[value] = _photo_bytes(400)
        return picked

    service._marketing_pick_references = fake_pick
    service._marketing_set_hero = _must_not_run
    copy_set_counts: list[int] = []

    def fake_copy_set(
        _title, _category, templates, *, subject="", caution="", key_info="",
        bullet_count=6, set_count=1, set_pieces=(),
    ):
        copy_set_counts.append(set_count)
        assert list(set_pieces) == [], "降级单件后不得点名件清单"
        return {
            key: MarketingCopy(headline=f"T {key}", subline="", bullets=["A"])
            for key in templates
        }

    service._marketing_copy_set = fake_copy_set
    forwarded: list[dict] = []

    def fake_render_blocks(**kwargs):
        forwarded.append(kwargs)
        return {"hero": b"hero", "details": [], "detail_source": "label"}

    monkeypatch.setattr(pipeline, "render_blocks", fake_render_blocks)
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"jpeg")
    notes: list[str] = []

    service._generate_marketing_images(
        1,
        2,
        title="Carbon Steel Diagonal Cutting Pliers 6 Inch",
        category="",
        reference_urls=["https://img.example/only.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        ai_notes=notes,
        mode="set",
    )

    assert forwarded[0]["hero_override"] is None, "降级后必须走 AI hero"
    assert forwarded[0]["set_count"] == 1
    assert copy_set_counts == [1]
    assert "marketing:set-mode:degraded-single" in notes
    assert not any(note.startswith("marketing:set-hero:") for note in notes)


def test_set_mode_reads_reference_bytes_when_cache_is_empty(monkeypatch) -> None:
    """回归：单张参考图时 _marketing_pick_references 不填 bytes_cache，
    套装模式必须兜底读图，否则件数检测与合成 hero 静默失效、退化成单件。"""
    import threading

    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import dimension_source_reuse
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"count": 2}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    from PIL import Image

    monkeypatch.setattr(
        dimension_source_reuse,
        "_subject_mask",
        lambda *_args, **_kwargs: Image.new("L", (400, 400), 255),
    )
    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda *_args, **_kwargs: _photo_bytes(800, (255, 255, 255)),
    )

    service = object.__new__(service_module.ProductProcessingService)
    service._reference_layout_lock = threading.Lock()
    service._reference_layout_cache = {}
    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._media_processor = lambda: object()
    service._marketing_category_id = lambda **_kwargs: "general"
    service._translate_combo_prompt = lambda text: str(text or "")
    service._persist_media_for_preview = lambda _parts, *_args, **_kwargs: ["preview://x"]
    read_values: list[str] = []

    def fake_reference_bytes(value: str) -> bytes:
        read_values.append(str(value))
        return _photo_bytes(400)

    service._marketing_reference_bytes = fake_reference_bytes
    # 模拟真实行为：只有 1 张候选时提前返回，完全不碰 bytes_cache。
    service._marketing_pick_references = lambda values, **_kwargs: [
        str(value) for value in values if str(value or "").strip()
    ][:1]
    service._marketing_copy_set = lambda _title, _category, templates, **_kwargs: {
        key: MarketingCopy(headline=f"T {key}", subline="", bullets=["A"])
        for key in templates
    }
    forwarded: list[dict] = []

    def fake_render_blocks(**kwargs):
        forwarded.append(kwargs)
        return {"hero": b"hero", "details": [], "detail_source": "label"}

    monkeypatch.setattr(pipeline, "render_blocks", fake_render_blocks)
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"jpeg")
    notes: list[str] = []

    service._generate_marketing_images(
        1,
        2,
        title="Pliers",
        category="",
        reference_urls=["https://img.example/only.jpg"],
        workspace_id="local",
        templates=["headline_hero"],
        ai_notes=notes,
        mode="set",
    )

    assert "https://img.example/only.jpg" in read_values, "cache 为空时必须兜底读图"
    assert forwarded[0]["set_count"] == 2, "件数检测必须真的跑起来"
    assert forwarded[0]["hero_override"], "合成 hero 必须接进 render_blocks"
    assert "marketing:set-count:2" in notes
    assert "marketing:set-hero:local" in notes


def test_compose_set_cards_adapts_to_piece_count() -> None:
    """件件一卡：2/3/4/5 件都能铺满画布，每件有编号与件名。"""
    from wh_local.modules.product_processing.domain.premium_composer import compose_set_cards

    copy = MarketingCopy(headline="COMPLETE 5-PIECE SET", subline="", bullets=[])
    for count in (2, 3, 4, 5):
        cards = [(_photo_bytes(300), f"Piece {index + 1}") for index in range(count)]
        out = compose_set_cards(cards, copy)
        image = Image.open(BytesIO(out))
        assert image.size == (1600, 1600)
        assert out[:2] == b"\xff\xd8"
    try:
        compose_set_cards([], copy)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("空卡片必须报错")


def test_set_lineup_reuses_infographic_engine_with_local_parts(monkeypatch) -> None:
    """套装清单复用信息图引擎：件坐标（本地合成映射）必须传进引线渲染。"""
    from wh_local.modules.product_processing.domain import infographic_composer
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )

    seen: dict[str, object] = {}

    def fake_render(kind, **kwargs):
        seen["kind"] = kind
        seen["callout_parts"] = kwargs.get("callout_parts")
        seen["details"] = kwargs.get("details")
        return b"jpeg"

    monkeypatch.setattr(infographic_composer, "render_infographic", fake_render)
    parts = [{"label": "Jaws", "x": 400.0, "y": 300.0}]
    details = [(_photo_bytes(200), "Jaws")]
    out = compose(
        plan=plan_for("set_lineup"),
        copy=MarketingCopy(headline="COMPLETE 3-PIECE SET", subline=""),
        blocks={"hero": _photo_bytes(400), "details": details, "category_id": "hand_tools"},
        callout_parts=parts,
        skeleton="S1",
    )
    assert out == b"jpeg"
    assert seen["kind"] == "set_lineup"
    assert seen["callout_parts"] == parts
    assert seen["details"] == details


def test_set_lineup_title_and_eight_piece_capacity() -> None:
    """套装清单标题差异化（IN THE BOX），8 件套引线/清单一个不丢。"""
    from wh_local.modules.product_processing.domain.infographic_composer import (
        _callout_svg,
        build_infographic_html,
    )
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_set_scene_prompt,
    )

    html = build_infographic_html(
        "set_lineup",
        hero=_photo_bytes(400),
        copy=MarketingCopy(headline="COMPLETE 8-PIECE SET", subline="Every tool in one kit"),
        details=[(_photo_bytes(120), f"Piece {index + 1}") for index in range(8)],
        callout_parts=[
            {"label": f"Piece {index + 1}", "x": 200.0 + index * 80, "y": 300.0 + index * 50}
            for index in range(8)
        ],
        category_id="hand_tools",
    )
    assert "IN THE" in html and "BOX" in html
    assert html.count('class="drow"') == 8
    assert "is-compact" in html

    svg = _callout_svg(
        [
            {"label": f"Piece {index + 1}", "x": 200.0 + index * 80, "y": 300.0 + index * 50}
            for index in range(8)
        ],
        size=1600,
        accent="#ff6a00",
        accent_light="#ffb27a",
    )
    # 8 个编号全画出来，且槽位不越出画布（槽距自适应压缩）
    import re

    assert svg.count("</text>") == 8
    slot_ys = [float(part) for part in re.findall(r'<text x="\d+\.?\d*" y="(\d+\.?\d*)"', svg)]
    assert len(slot_ys) == 8 and max(slot_ys) < 1600

    # 场景化提示词点名件名（防漏件/并件）
    prompt = build_set_scene_prompt(3, ["Jaws", "Grip", "Blade"])
    assert "EXACTLY 3 separate pieces (Jaws, Grip, Blade)" in prompt
    # 件名数量与件数不符就不点名（不给模型混乱信息）
    assert "Jaws" not in build_set_scene_prompt(3, ["Jaws"])


def test_marketing_set_hero_maps_piece_coords_through_compose(monkeypatch) -> None:
    """合成保留原图摆位：件坐标经 裁剪→缩放→粘贴 变换后必须落在画布内且带抠图。"""
    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.domain import dimension_source_reuse

    monkeypatch.setattr(
        dimension_source_reuse,
        "_subject_mask",
        lambda _image, model_name=None: Image.new("L", (400, 400), 255),
    )
    service = object.__new__(service_module.ProductProcessingService)
    pieces: list[dict] = []
    hero = service._marketing_set_hero(
        _photo_bytes(400),
        pieces_meta=[
            {"name": "Jaws", "x": 300.0, "y": 300.0},
            {"name": "Grip", "x": 700.0, "y": 700.0},
        ],
        pieces_out=pieces,
    )
    assert hero
    assert [item["name"] for item in pieces] == ["Jaws", "Grip"]
    for item in pieces:
        assert 0.0 <= item["x"] <= 1000.0 and 0.0 <= item["y"] <= 1000.0
    # 件坐标在画布中心附近（源图居中粘贴），且互相分开
    assert abs(pieces[0]["x"] - pieces[1]["x"]) >= 100
    assert all(item["crop"] for item in pieces)


def test_marketing_set_scene_hero_falls_back_and_rejects_bad_count(monkeypatch) -> None:
    """双轨 hero：任何失败都回退本地合成；不合格候选逐张验，第二名合格也能用；
    带中文擦不掉的重绘直接淘汰。"""
    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.domain import marketing_gen

    class _Photo:
        def __init__(self, content: bytes) -> None:
            self.content = content

    service = object.__new__(service_module.ProductProcessingService)
    service._marketing_vision_data_url = lambda data: "data:image/jpeg;base64,AA"
    service._marketing_has_chinese = lambda _content: False
    notes: list[str] = []

    # 渲染层炸掉：返回空（调用方回退本地合成）
    def _boom(*_args, **_kwargs):
        raise RuntimeError("down")

    service._marketing_render = _boom
    assert (
        service._marketing_set_scene_hero(
            object(), b"hero", ["ref"], set_count=3,
            judge=None, judge_refs=[], ai_notes=notes, pro_state={},
        )
        == b""
    )

    # 两张候选：打分第一张不合格时继续验第二张（以前只看第一名直接放弃）
    renders = iter([b"scene-a", b"scene-b"])
    service._marketing_render = lambda *_args, **_kwargs: _Photo(next(renders, b""))
    monkeypatch.setattr(
        marketing_gen,
        "judge_order",
        lambda candidates, **_kwargs: list(range(len(candidates))),
    )
    checks: list[bytes] = []

    def _check(content, *_args, **_kwargs):
        checks.append(content)
        return content != b"scene-a"

    service._marketing_scene_ok = _check
    out = service._marketing_set_scene_hero(
        object(), b"hero", ["ref"], set_count=3,
        judge=None, judge_refs=[], ai_notes=notes, pro_state={},
    )
    assert out == b"scene-b"
    assert checks == [b"scene-a", b"scene-b"]
    assert "marketing:set-hero:scene-rejected" in notes
    assert "marketing:set-hero:scene" in notes

    # 全部不合格：回退本地合成，不留升级成功标记
    notes.clear()
    renders = iter([b"scene-c", b"scene-d"])
    service._marketing_scene_ok = lambda *_args, **_kwargs: False
    assert (
        service._marketing_set_scene_hero(
            object(), b"hero", ["ref"], set_count=3,
            judge=None, judge_refs=[], ai_notes=notes, pro_state={},
        )
        == b""
    )
    assert "marketing:set-hero:scene" not in notes

    # 中文硬门：擦不干净的重绘直接淘汰，不进排版
    notes.clear()
    renders = iter([b"scene-e", b"scene-f"])
    service._marketing_has_chinese = lambda _content: True
    service._marketing_erase_chinese = lambda content: (content, 0)
    assert (
        service._marketing_set_scene_hero(
            object(), b"hero", ["ref"], set_count=3,
            judge=None, judge_refs=[], ai_notes=notes, pro_state={},
        )
        == b""
    )
    assert "marketing:set-hero:scene-chinese-rejected" in notes


def test_scene_check_prompt_and_parse() -> None:
    """场景语义校验：点名件清单、明确忽略道具；解析失败返回 None 走数件数兜底。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_scene_check_messages,
        parse_scene_check_response,
    )

    messages = build_scene_check_messages(
        "data:image/jpeg;base64,AA", 3, ["Jaws", "Grip", "Blade"]
    )
    text = messages[1]["content"][-1]["text"]
    assert "exactly 3 separate product pieces (Jaws, Grip, Blade)" in text
    assert "Ignore props" in text
    assert "no extra product pieces" in text

    assert parse_scene_check_response('{"ok": true}') is True
    assert parse_scene_check_response('{"ok": false, "issue": "one piece missing"}') is False
    assert parse_scene_check_response("cannot tell") is None
    assert parse_scene_check_response('{"issue": "no verdict"}') is None


def test_title_set_count_cross_checks_visual(monkeypatch) -> None:
    """件数以主图视觉为准：标题线索冲突只留痕不覆盖（否则图上 5 件、角标写 3 件）。"""
    from wh_local.modules.product_processing import service as service_module

    assert service_module._title_set_count("3pcs Wire Pliers Set") == 3
    assert service_module._title_set_count("3-Piece Kitchen Knife Set") == 3
    assert service_module._title_set_count("6 Inch Cutter") == 0

    from wh_local.modules.product_processing import doubao_ark

    service = object.__new__(service_module.ProductProcessingService)

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return '{"count": 5, "pieces": []}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    service._marketing_vision_data_url = lambda data: "data:image/jpeg;base64,AA"
    notes: list[str] = []
    count = service._marketing_set_count(
        _photo_bytes(400), title="3pcs Pliers Set", force=True, ai_notes=notes
    )
    assert count == 5  # 视觉件数优先，不被标题拉低
    assert any(note.startswith("marketing:set-count:conflict:visual5-title3") for note in notes)

    # 件名与最终件数一致（5 个）：正常采用
    class _FakeArkWithNames(_FakeArk):
        def complete(self, *_args, **_kwargs) -> str:
            return (
                '{"count": 5, "pieces": [{"name": "A", "x": 100, "y": 100},'
                ' {"name": "B", "x": 300, "y": 100}, {"name": "C", "x": 500, "y": 100},'
                ' {"name": "D", "x": 700, "y": 100}, {"name": "E", "x": 900, "y": 100}]}'
            )

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArkWithNames)
    names: list[str] = []
    meta: list[dict] = []
    count = service._marketing_set_count(
        _photo_bytes(400),
        title="3pcs Pliers Set",
        force=True,
        pieces_out=names,
        pieces_meta_out=meta,
    )
    assert count == 5
    assert names == ["A", "B", "C", "D", "E"]
    assert len(meta) == 5


def test_set_value_and_flow_composers_render() -> None:
    """组合价值对比图与协同流程带：2-5 件都成图，空卡片报错。"""
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        compose,
        plan_for,
    )
    from wh_local.modules.product_processing.domain.premium_composer import (
        compose_set_flow,
        compose_set_value,
    )

    copy = MarketingCopy(headline="ONE COMPLETE TOOL SET", subline="Ready to work together")
    hero = _photo_bytes(500, (180, 170, 150))
    for count in (2, 3, 4, 5):
        cards = [(_photo_bytes(200), f"Piece {index + 1}") for index in range(count)]
        for out in (
            compose_set_value(hero, cards, copy, count),
            compose_set_flow(cards, copy),
        ):
            assert out[:2] == b"\xff\xd8"
            assert Image.open(BytesIO(out)).size == (1600, 1600)
    for fn in (compose_set_flow,):
        try:
            fn([], copy)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError("空卡片必须报错")

    # 管线路由：set_value/set_flow 出图并留痕
    notes: list[str] = []
    out = compose(
        plan=plan_for("set_value"),
        copy=copy,
        blocks={
            "hero": hero,
            "details": [(_photo_bytes(200), "Piece 1")],
            "category_id": "hand_tools",
            "set_count": 3,
        },
        engine_notes=notes,
        skeleton="S1",
    )
    assert out and out[:2] == b"\xff\xd8"
    assert notes[-1].startswith("set_value:"), notes[-1]


def test_set_badges_and_scene_anchor_hierarchy() -> None:
    """件数角标落全家福/套装清单；场景化提示词带 anchor 主次构图规则。"""
    from wh_local.modules.product_processing.domain.html_composer import (
        build_skeleton_html,
    )
    from wh_local.modules.product_processing.domain.infographic_composer import (
        build_infographic_html,
    )
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_set_scene_prompt,
    )

    html = build_infographic_html(
        "set_lineup",
        hero=_photo_bytes(400),
        copy=MarketingCopy(headline="COMPLETE SET", subline=""),
        details=[(_photo_bytes(120), "Piece 1")],
        callout_parts=[],
        category_id="hand_tools",
        badge="3-PIECE SET",
    )
    assert "3-PIECE SET" in html

    sk = build_skeleton_html(
        template="set_family",
        skeleton="S3",
        hero=_photo_bytes(400),
        headline="THE COMPLETE SET",
        subline="",
        category_id="hand_tools",
        badge="5-PIECE SET",
    )
    assert "5-PIECE SET" in sk

    prompt = build_set_scene_prompt(3, ["Jaws", "Grip", "Blade"])
    assert "visual hierarchy" in prompt
    assert "gently staggered" in prompt
    assert "tidy clusters" in build_set_scene_prompt(7)
    # 参考图只提供商品：必须显式要求忽略拼图/贴图/文字，否则模型会照抄
    assert "ignore and do NOT reproduce" in prompt
    assert "stickers" in prompt
    # 场景实拍：环境按品类走（夹克套装放工作台是错的），件数/外观仍是硬约束
    life = build_set_scene_prompt(3, ["Jaws", "Grip", "Blade"], lifestyle=True)
    assert "lifestyle photograph" in life
    assert "natural environment" in life
    assert "only a few subtle props" in life
    assert "Do NOT add, omit, merge" in life
    assert "seamless soft backdrop" not in life
    apparel_life = build_set_scene_prompt(
        2, ["padded jacket", "track pants"], lifestyle=True,
        category_id="apparel_accessories",
    )
    assert "bedroom or entryway" in apparel_life
    assert "workbench" not in apparel_life
    tools_life = build_set_scene_prompt(
        3, ["Jaws", "Grip", "Blade"], lifestyle=True, category_id="hand_tools"
    )
    assert "workshop bench" in tools_life
    apparel_studio = build_set_scene_prompt(
        2, ["padded jacket", "track pants"], category_id="apparel_accessories"
    )
    assert "clean flat lay" in apparel_studio
    assert "no mannequin" in apparel_studio
    # 用户明确要求：有模特也不许画出来（服装图只展示商品本身）
    assert "No people" in apparel_studio
    assert "No people" in life
    assert "no people" in build_prompt("white_main").lower()

    # 打样组件（信息图同款语言）：全家福海报与组合价值对比
    from wh_local.modules.product_processing.domain.infographic_composer import (
        _set_family_html,
        _set_value_html,
    )

    family = _set_family_html(
        hero=_photo_bytes(400),
        copy=MarketingCopy(headline="THE COMPLETE SET", subline=""),
        category_id="hand_tools",
        size=1600,
        badge="3-PIECE SET",
    )
    assert "THE COMPLETE SET" in family and "3-PIECE SET" in family
    # 角标只出现一次：kicker 不再复读件数（曾左上/右上都是 3-PIECE SET）
    assert family.count("3-PIECE SET") == 1
    value = _set_value_html(
        hero=_photo_bytes(400),
        details=[(_photo_bytes(120), "Piece 1")],
        copy=MarketingCopy(headline="WHY BUY THE SET", subline="One order"),
        category_id="hand_tools",
        size=1600,
        set_count=3,
    )
    assert "BUY SEPARATELY" in value
    assert "ONE COMPLETE SET" in value
    assert "All 3 pieces included" in value

    # 场景实拍：全幅 lifestyle 图（无角标/清单，字极少）
    from wh_local.modules.product_processing.domain.infographic_composer import (
        _set_scene_html,
    )

    scene = _set_scene_html(
        hero=_photo_bytes(400),
        copy=MarketingCopy(
            headline="READY FOR THE WORKSHOP",
            subline="",
            bullets=["Forged Steel", "Comfort Grip"],
        ),
        category_id="hand_tools",
        size=1600,
    )
    assert "READY FOR THE WORKSHOP" in scene
    assert "IN REAL LIFE" in scene
    assert "FORGED STEEL" in scene
    assert "object-fit:cover" in scene


def test_set_copy_bullets_cover_piece_list() -> None:
    """套装文案短词数必须容得下件清单：4 个短词配 5 件套会与提示词自相矛盾。"""
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")
    assert "bullet_count = max(bullet_count, min(6, set_count))" in source


def test_white_main_derives_from_clean_set_hero() -> None:
    """白底主图派生源必须优先套装本地合成图：场景实拍带环境道具，抠图会夹带背景。"""
    from pathlib import Path as _Path

    import wh_local.modules.product_processing.service as service_module

    source = _Path(service_module.__file__).read_text(encoding="utf-8")
    assert "derived_hero = set_hero" in source


def test_set_fallback_templates_dedupe() -> None:
    """套装降级映射后必须去重：否则同一张「大字卖点」会重复出 2-3 次。"""
    from wh_local.modules.product_processing.service import _set_fallback_templates

    assert _set_fallback_templates(
        ["set_scene", "set_family", "set_value", "set_lineup"]
    ) == ["headline_hero", "infographic_details"]
    # 非套装版式原样保留、顺序不变
    assert _set_fallback_templates(["feature_cards", "set_cards"]) == [
        "feature_cards",
    ]


def test_fill_set_pieces_crops_keyed_by_raw_piece_name(monkeypatch) -> None:
    """件卡裁图必须按原始件名回填：display_label 会大写首字母，键对不上导致
    件件一卡永远退回通用细节图（实测 4 件套只有 1 张通用裁图）。"""
    from wh_local.modules.product_processing.domain import detail_specs
    from wh_local.modules.product_processing.service import ProductProcessingService

    class _Spec:
        def __init__(self, label: str) -> None:
            self.feature_id = label.replace(" ", "_")
            self.part = f"the {label}"
            self.display_label = label[:1].upper() + label[1:]
            self.must_show = (label,)
            self.crop = (0.1, 0.1, 0.4, 0.4)

    monkeypatch.setattr(
        detail_specs,
        "specs_from_callout_parts",
        lambda parts, limit=4, crop_side=0.30: [
            _Spec(str(item["label"])) for item in parts
        ],
    )
    monkeypatch.setattr(
        detail_specs,
        "crop_reference_bytes",
        lambda content, crop, pad_ratio=0.04: b"crop-bytes",
    )
    pieces = [
        {"name": "knit wide-leg pants", "x": 200.0, "y": 300.0},
        {"name": "long cardigan", "x": 700.0, "y": 300.0},
    ]
    out: list[dict] = []
    ProductProcessingService._fill_set_pieces(
        None,
        b"reference",
        pieces,
        out,
        source_size=(500, 500),
        crop_box=(0, 0, 500, 500),
        scale=1.0,
        paste_at=(0, 0),
        side=1000,
    )
    assert [item["name"] for item in out] == [
        "knit wide-leg pants",
        "long cardigan",
    ]
    # 两张件卡都要有真实裁图；坐标映射仍可用
    assert all(item["crop"] == b"crop-bytes" for item in out)
    assert all(0 <= item["x"] <= 1000 and 0 <= item["y"] <= 1000 for item in out)


def test_piece_card_never_shows_model_skin() -> None:
    """件卡只出不含模特的图：干净裁切直接用；疑似带人的裁切视觉定夺——
    米色商品放行，真模特就生成纯商品件图，仍不合格宁可弃卡。"""
    import wh_local.modules.product_processing.service as service_module

    service = object.__new__(service_module.ProductProcessingService)
    item = {"name": "grey t-shirt", "x": 500.0, "y": 500.0, "crop": b""}
    skin = _photo_bytes(200, (220, 170, 140))  # 肤色占比超「干净」上限
    clean = _photo_bytes(200, (120, 120, 200))  # 非肤色

    # 干净裁切：快路径直接用，不触发视觉/生成
    service._marketing_piece_card_from_hero = lambda *args, **kwargs: clean
    service._marketing_has_person_vision = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("clean crop must not trigger person check")
    )
    service._marketing_style_detail = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("clean crop must not trigger generation")
    )
    assert service._marketing_piece_card(_photo_bytes(), item) == clean

    # 疑似带人但视觉说没有（米色商品）：直接用，不生成
    service._marketing_piece_card_from_hero = lambda *args, **kwargs: skin
    service._marketing_has_person_vision = lambda *args, **kwargs: False
    service._marketing_style_detail = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("beige product must not trigger generation")
    )
    assert service._marketing_piece_card(_photo_bytes(), item) == skin

    # 真模特：生成纯商品件图（结果也要验人）
    styled_calls: list[str] = []
    service._marketing_has_person_vision = lambda content, **kwargs: content == skin

    def _styled(_crop, label, **kwargs):
        styled_calls.append(label)
        return clean

    service._marketing_style_detail = _styled
    assert service._marketing_piece_card(_photo_bytes(), item) == clean
    assert styled_calls == ["grey t-shirt"]

    # 生成也带模特/生成失败：弃卡（返回空）
    service._marketing_style_detail = lambda *args, **kwargs: skin
    assert service._marketing_piece_card(_photo_bytes(), item) == b""
    service._marketing_style_detail = lambda *args, **kwargs: b""
    assert service._marketing_piece_card(_photo_bytes(), item) == b""


def test_set_templates_degrade_when_piece_cards_incomplete() -> None:
    """件卡不齐时件清单/件件一卡等版式必须降级，不能与 N-PIECE 角标矛盾。"""
    import wh_local.modules.product_processing.service as service_module

    source = Path(service_module.__file__).read_text(encoding="utf-8")
    assert "marketing:set-pieces:cards-missing:" in source
    # 本地位图套装版式跳过 S1-S4 成图终检（必然 qc-failed 后又被保留，白花调用）
    assert "template not in _SET_TEMPLATES" in source


def test_listing_piece_names_feed_count_prompt_and_labels_enrich() -> None:
    """真件清单提取只认显式枚举、只作提示喂给数件数；件标签升级只匹配不编造。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_set_count_messages,
    )
    from wh_local.modules.product_processing.domain.premium_composer import (
        enrich_piece_label,
    )
    from wh_local.modules.product_processing.service import _extract_title_piece_names

    names = _extract_title_piece_names(
        "3-Piece Pliers Set Includes: Long Nose Pliers, Diagonal Cutters, Combination Pliers"
    )
    assert names == [
        "Long Nose Pliers",
        "Diagonal Cutters",
        "Combination Pliers",
    ]
    # 中文件名不收（画进图里必废）；没有显式枚举不猜
    assert _extract_title_piece_names("工具套装（含钳子、扳手、螺丝刀）") == []
    assert _extract_title_piece_names("8 in 1 Ratchet Socket Wrench Set") == []
    # 补充文本（重要信息）里的清单也认
    assert _extract_title_piece_names("", "Set Includes: Hammer, Tape Measure") == [
        "Hammer",
        "Tape Measure",
    ]

    messages = build_set_count_messages(
        "data:image/jpeg;base64,AAAA", listing_names=["Jaws", "Grip"]
    )
    text = messages[1]["content"][-1]["text"]
    assert "The listing text names these pieces: Jaws, Grip" in text
    assert "count the pieces independently" in text
    # 不给清单时不出现提示行
    plain = build_set_count_messages("data:image/jpeg;base64,AAAA")
    assert "names these pieces" not in plain[1]["content"][-1]["text"]

    # 件标签升级：含件名的更长卖点短词胜出；裸名/匹配不上就用件名，绝不编
    assert enrich_piece_label("Jaws", ["Sharp Jaws", "Rust Proof"]) == "Sharp Jaws"
    assert enrich_piece_label("Jaws", ["Jaws", "Rust Proof"]) == "Jaws"
    assert enrich_piece_label("Pivot", ["Sharp Jaws"]) == "Pivot"
    assert enrich_piece_label("Pivot", []) == "Pivot"


def test_marketing_set_hero_composes_and_fails_closed(monkeypatch) -> None:
    """套装 hero 本地合成：mask 正常出 1600 JPEG；抠图失败/空输入返回 b''（调用方回退 AI hero）。"""
    from io import BytesIO

    from PIL import Image

    from wh_local.modules.product_processing import service as service_module
    from wh_local.modules.product_processing.domain import dimension_source_reuse

    service = object.__new__(service_module.ProductProcessingService)
    monkeypatch.setattr(
        dimension_source_reuse,
        "_subject_mask",
        lambda *_args, **_kwargs: Image.new("L", (400, 400), 255),
    )
    composed = service._marketing_set_hero(_photo_bytes(400))
    assert composed.startswith(b"\xff\xd8"), "合成 hero 必须是 JPEG"
    assert Image.open(BytesIO(composed)).size == (1600, 1600)

    monkeypatch.setattr(dimension_source_reuse, "_subject_mask", lambda *_args, **_kwargs: None)
    assert service._marketing_set_hero(_photo_bytes(400)) == b""
    assert service._marketing_set_hero(b"") == b""


def test_set_prompts_add_piece_count_dimension_single_unchanged() -> None:
    """多件套择优/终检提示词带件数判据；单件输出与旧版逐字一致（@@SET@@ 整行剔除）。"""
    import re

    from wh_local.modules.product_processing.domain.marketing_gen import (
        judge_order,
        verify_candidate_messages,
        verify_composed_messages,
    )

    ref_urls = ["data:image/jpeg;base64,AA"]
    review_url = "data:image/jpeg;base64,BB"
    single = verify_candidate_messages(ref_urls, review_url, "S1")
    text = single[1]["content"][-1]["text"]
    assert "@@SET@@" not in text
    assert "set completeness" not in text
    # 单件提示词结构与旧版一致：layout 条目后直接空行 + Return，中间不多行
    assert re.search(r"do not fail for that\.\n\nReturn ONLY JSON", text)
    assert single == verify_candidate_messages(ref_urls, review_url, "S1", 1)

    set_text = verify_candidate_messages(ref_urls, review_url, "S1", 3)[1]["content"][-1]["text"]
    assert "5. set completeness" in set_text
    assert "a set of 3 separate pieces" in set_text

    qc_single = verify_composed_messages(ref_urls, review_url, "S2")
    qc_single_text = qc_single[1]["content"][-1]["text"]
    assert "set completeness" not in qc_single_text
    assert re.search(r"do not fail for that\.\n\nReturn ONLY JSON", qc_single_text)

    qc_set_text = verify_composed_messages(ref_urls, review_url, "S2", 3)[1]["content"][-1]["text"]
    assert "5. set completeness" in qc_set_text
    assert "a set of 3 separate pieces" in qc_set_text

    captured: dict = {}

    def fake_complete(messages):
        captured["messages"] = messages
        return '{"best": 0}'

    judge_order(
        [_photo_bytes(200), _photo_bytes(200, (10, 10, 10))],
        complete=fake_complete,
        set_count=2,
    )
    judge_text = captured["messages"][1]["content"][-1]["text"]
    assert "6. set completeness" in judge_text
    assert "a set of 2 separate pieces" in judge_text


def test_generate_marketing_image_api_set_mode_forwarding(monkeypatch) -> None:
    """单图入口套装模式：强制数件数、合成 hero 与 set_count 透传进 render_blocks/文案。"""
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline

    class _FakeArk:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs) -> str:
            return "{}"

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", _FakeArk)
    service = object.__new__(service_module.ProductProcessingService)

    class _Repo:
        def get_draft(self, _draft_id, **_kwargs):
            return {"id": 2, "title": "Pliers Kit", "raw_payload": {"category_path": ""}}

    class _Assets:
        def save_generated_image(self, *_args, **_kwargs):
            return "preview://m"

    service.repository = _Repo()
    service.assets = _Assets()
    service._display_url = lambda path: str(path)
    service._media_processor = lambda: object()
    service._marketing_reference_values = lambda *_args, **_kwargs: ["https://img.example/a.jpg"]
    service._marketing_pick_references = lambda values, **_kwargs: list(values)[:1]
    service._marketing_reference_bytes = lambda _value: _photo_bytes(400)
    service._marketing_category_id = lambda **_kwargs: "general"
    service._marketing_judge_reference_urls = lambda _refs: []
    service._ensure_marketing_layout_plan = lambda *_args, **_kwargs: {}
    service._translate_combo_prompt = lambda text: str(text or "")
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)

    set_count_kwargs: list[dict] = []

    def fake_set_count(*_args, **kwargs):
        set_count_kwargs.append(kwargs)
        pieces_out = kwargs.get("pieces_out")
        if pieces_out is not None:
            pieces_out.extend(["Pipe A", "Pipe B", "Pipe C"])
        return 3

    service._marketing_set_count = fake_set_count
    hero_inputs: list[bytes] = []

    def fake_set_hero(data, **_kwargs):
        hero_inputs.append(data)
        return b"set-hero"

    service._marketing_set_hero = fake_set_hero
    copy_set_counts: list[int] = []
    copy_set_pieces: list[list[str]] = []

    def fake_copy(
        title,
        category,
        template,
        *,
        subject="",
        caution="",
        key_info="",
        bullet_count=6,
        set_count=1,
        set_pieces=(),
    ):
        copy_set_counts.append(set_count)
        copy_set_pieces.append(list(set_pieces))
        return MarketingCopy(headline="TOUGH", subline="", bullets=["A"])

    service._marketing_copy = fake_copy
    forwarded: list[dict] = []

    def fake_render_blocks(**kwargs):
        forwarded.append(kwargs)
        return {"hero": b"hero", "details": [], "detail_source": "label"}

    monkeypatch.setattr(pipeline, "render_blocks", fake_render_blocks)
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"jpeg")

    result = service.generate_marketing_image_api(
        2, "headline_hero", workspace_id="local", mode="set"
    )

    assert set_count_kwargs and set_count_kwargs[0].get("force") is True
    assert hero_inputs == [_photo_bytes(400)]
    assert forwarded[0]["hero_override"] == b"set-hero"
    assert forwarded[0]["set_count"] == 3
    assert copy_set_counts == [3]
    # 单图入口同样把件名带进文案
    assert copy_set_pieces == [["Pipe A", "Pipe B", "Pipe C"]]
    assert result["draft_id"] == 2


def test_set_piece_names_parsed_and_forwarded_to_prompts() -> None:
    """件名解析规则：数量一致才采用、非 ASCII 丢弃；
    数件消息支持多图；文案带件清单；细节挑图带「覆盖不同件」约束。"""
    from wh_local.modules.product_processing.domain.marketing_gen import (
        build_detail_pick_messages,
        build_set_count_messages,
        parse_set_count_details,
    )
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_set_messages,
    )

    count, pieces = parse_set_count_details(
        '{"count": 3, "pieces": ["Long Nose Pliers", "Diagonal Cutters", '
        '"Combination Pliers"]}'
    )
    assert count == 3 and [item["name"] for item in pieces] == [
        "Long Nose Pliers",
        "Diagonal Cutters",
        "Combination Pliers",
    ]

    # 新格式带件坐标（套装清单引线用）；旧纯名字格式仍兼容（坐标为空）
    count, pieces = parse_set_count_details(
        '{"count": 2, "pieces": [{"name": "Jaws", "x": 300, "y": 500},'
        ' {"name": "Grip", "x": 700, "y": 820}]}'
    )
    assert count == 2
    assert pieces[0] == {"name": "Jaws", "x": 300.0, "y": 500.0}
    assert pieces[1]["y"] == 820.0

    # 件名数量与件数不符：整体丢弃（宁可不点名，也不点错名）
    count, pieces = parse_set_count_details('{"count": 3, "pieces": ["A", "B"]}')
    assert count == 3 and pieces == []

    # 中文件名丢弃；丢弃后数量不符 → 整体丢
    count, pieces = parse_set_count_details('{"count": 2, "pieces": ["钳子", "Grip"]}')
    assert count == 2 and pieces == []

    # 单件不点名
    count, pieces = parse_set_count_details('{"count": 1, "pieces": ["X"]}')
    assert count == 1 and pieces == []

    # 数件消息支持多图（最多 3 张）
    messages = build_set_count_messages(
        [
            "data:image/jpeg;base64,AA",
            "data:image/jpeg;base64,BB",
            "data:image/jpeg;base64,CC",
            "data:image/jpeg;base64,DD",
        ]
    )
    content = messages[1]["content"]
    assert sum(1 for item in content if item["type"] == "image_url") == 3
    assert "pieces" in content[-1]["text"]

    # 文案提示词带件清单（前几条短词就是件名）
    copy_messages = build_copy_set_messages(
        "Pliers Set",
        "",
        ["headline_hero"],
        set_count=3,
        set_pieces=["Long Nose Pliers", "Diagonal Cutters", "Combination Pliers"],
    )
    copy_text = copy_messages[1]["content"]
    assert "Set pieces" in copy_text
    assert "Diagonal Cutters" in copy_text

    # 细节挑图：套装要求覆盖不同件；单件不得出现该约束
    detail_set = build_detail_pick_messages(
        ["data:image/jpeg;base64,CC"], set_count=3
    )
    assert "DIFFERENT pieces" in detail_set[1]["content"][-1]["text"]
    detail_single = build_detail_pick_messages(["data:image/jpeg;base64,CC"])
    assert "DIFFERENT pieces" not in detail_single[1]["content"][-1]["text"]



def test_viewpoint_rotation_for_volumetric_products() -> None:
    """帽子/包/鞋这类立体件走视点轮换（正/侧/背/俯），不是平面旋转。"""
    from wh_local.modules.product_processing.domain.marketing_poses import (
        looks_volumetric,
        pose_rule,
        viewpoint_for,
    )

    assert looks_volumetric("Corduroy Baseball Cap", "")
    assert looks_volumetric("", "a leather tote bag")
    assert not looks_volumetric("Wire Stripper", "cutting pliers")

    first = viewpoint_for(0)
    second = viewpoint_for(2)
    assert first == "front" and second == "side"
    rule = pose_rule(second)
    assert "CAMERA VIEWPOINT" in rule and "side profile" in rule
    # 平面商品仍然走原来的倾斜/对角规则
    assert "orientation" in pose_rule("tilt_right").lower()
    # 平面商品的 3/4 转角姿势不能被同名视点键劫持成 CAMERA VIEWPOINT
    assert "orientation" in pose_rule("three_quarter").lower()



def test_category_packs_cover_five_categories() -> None:
    """5 个主力品类有增量包（零件/材质/禁忌/证据）；其余不拼，保持现状。"""
    from wh_local.modules.product_processing.domain.marketing_gen import build_prompt
    from wh_local.modules.product_processing.domain.premium_prompts import (
        CATEGORY_PACKS,
        build_category_pack,
    )

    assert set(CATEGORY_PACKS) == {
        "hand_tools", "apparel_accessories", "home_kitchen", "passive_tech", "beauty_tools"
    }
    tool = build_prompt("headline_hero", "hand_tools")
    assert "PARTS TO KEEP" in tool and "AVOID" in tool and "PROOF" in tool
    assert "extra handle" in tool
    # 有包时不重复拼通用材质句
    assert "flat uniform grey metal" not in tool
    # 未命中品类：无包，但有通用材质兜底
    pet = build_prompt("headline_hero", "pet_supplies")
    assert "PARTS TO KEEP" not in pet
    assert "ambient-occlusion" in pet
    assert build_category_pack("general") == ""
