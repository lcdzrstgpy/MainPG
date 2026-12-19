from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from wh_local.modules.product_processing import service as service_module
from wh_local.modules.product_processing.domain.image_budget import ImageBudget
from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy
from wh_local.modules.product_processing.infrastructure import media as media_module
from wh_local.modules.product_processing.service import ProductProcessingService


@pytest.fixture
def studio(monkeypatch):
    from wh_local.modules.product_processing.domain import html_composer, layout_variants, studio_poster

    monkeypatch.setattr(studio_poster, "STUDIO_FUSION_PROMPT", "offline studio fusion prompt")
    service = object.__new__(ProductProcessingService)
    original = b"original-product-bytes"
    raw = b"raw-ai-photo-with-original-text"
    candidate = b"ai-photo-with-local-headline"
    fallback = b"local-fallback-poster"
    copy = MarketingCopy(headline="OFFLINE HEADLINE", subline="Original product")
    notes = []
    processor = object()
    state = {"enabled": True, "image_budget": ImageBudget(20)}
    reference = Mock(return_value=original)
    render = Mock(return_value=SimpleNamespace(content=raw, provider="offline-provider", model="offline-model"))
    qc = Mock(return_value=(True, []))
    persist = Mock(return_value=["preview:offline"])
    build = Mock(return_value=b"studio-draft")
    overlay = Mock(return_value=candidate)
    compose = Mock(return_value=fallback)
    layout_only = Mock(return_value=False)
    cutout = Mock(return_value=b"isolated-ai-product")
    monkeypatch.setattr(layout_variants, "studio_backdrop", lambda _: "offline-missing-backdrop")
    monkeypatch.setattr(studio_poster, "build_studio_draft", build)
    monkeypatch.setattr(studio_poster, "overlay_studio_copy", overlay)
    monkeypatch.setattr(studio_poster, "compose_studio_fallback", compose)
    monkeypatch.setattr(studio_poster, "studio_failure_is_layout_only", layout_only)
    monkeypatch.setattr(html_composer, "studio_product_cutout", cutout)
    monkeypatch.setattr(service, "_marketing_reference_bytes", reference)
    monkeypatch.setattr(service, "_marketing_render", render)
    monkeypatch.setattr(service, "_marketing_qc_composed", qc)
    monkeypatch.setattr(service, "_persist_media_for_preview", persist)
    monkeypatch.setattr(service, "_detail_photo_type", lambda _: ("image/png", ".png"))
    monkeypatch.setattr(service, "_marketing_dechinese", Mock(side_effect=AssertionError("must preserve rejected bytes")))

    def run(**overrides):
        kwargs = dict(
            processor=processor, refs=["offline-ref"], judge_refs=["judge-ref"], copy=copy,
            variant_seed=37, render_state=state, tier="highest", task_id=11, draft_id=22,
            workspace_id="offline", ai_notes=notes,
        )
        kwargs.update(overrides)
        return service._marketing_studio_once(**kwargs)

    return SimpleNamespace(
        service=service, original=original, raw=raw, candidate=candidate, fallback=fallback,
        copy=copy, notes=notes, processor=processor, state=state, reference=reference,
        render=render, qc=qc, persist=persist, build=build, overlay=overlay, compose=compose,
        layout_only=layout_only, cutout=cutout, run=run, poster=studio_poster,
    )


def _assert_rejected(part, content, reason):
    assert part.content == content
    assert part.stage == "marketing_rejected"
    assert part.review_status == "qc_failed"
    assert part.review_reason == reason
    assert part.library_only is True
    assert part.content_type == "image/png" and part.suffix == ".png"
    assert part.reference_count == 1


def test_studio_success_renders_once_and_verifies_overlaid_candidate(studio):
    assert studio.run() == (studio.candidate, True, studio.raw)
    studio.build.assert_called_once_with(studio.original, "offline-missing-backdrop")
    studio.render.assert_called_once_with(
        studio.processor, studio.poster.STUDIO_FUSION_PROMPT,
        ["offline-ref", "data:image/png;base64," + base64.b64encode(b"studio-draft").decode("ascii")],
        studio.notes, studio.state, tier="highest", single_attempt=True,
    )
    studio.overlay.assert_called_once_with(studio.raw, studio.copy, "offline-missing-backdrop")
    studio.qc.assert_called_once_with(
        studio.candidate, ["judge-ref"], "headline_hero", "S2", studio.notes, people_ok=False,
    )
    studio.persist.assert_not_called()
    studio.compose.assert_not_called()
    studio.cutout.assert_not_called()


def test_identity_failure_uses_original_and_retains_exact_overlaid_bytes(studio):
    issues = ["wrong product identity", "different color"]
    studio.qc.side_effect = [(False, issues), (True, [])]

    assert studio.run() == (studio.fallback, False, studio.original)

    studio.render.assert_called_once()
    studio.cutout.assert_not_called()
    studio.compose.assert_called_once_with(studio.original, studio.copy, "offline-missing-backdrop")
    studio.layout_only.assert_called_once_with(issues)
    studio.persist.assert_called_once()
    args = studio.persist.call_args.args
    assert args[1:] == (11, 22, "offline")
    _assert_rejected(args[0][0], studio.candidate, "wrong product identity|different color")
    assert args[0][0].provider == "offline-provider"
    assert args[0][0].model == "offline-model"
    assert [call.args[0] for call in studio.qc.call_args_list] == [studio.candidate, studio.fallback]


def test_layout_failure_cuts_out_raw_photo_before_local_fallback(studio):
    studio.layout_only.return_value = True
    studio.qc.side_effect = [(False, ["headline overlap"]), (True, [])]

    assert studio.run() == (studio.fallback, False, b"isolated-ai-product")

    studio.cutout.assert_called_once_with(studio.raw)
    studio.compose.assert_called_once_with(b"isolated-ai-product", studio.copy, "offline-missing-backdrop")
    _assert_rejected(studio.persist.call_args.args[0][0], studio.candidate, "headline overlap")
    studio.render.assert_called_once()
    assert "marketing:headline_hero:local-fallback:ai-subject" in studio.notes


@pytest.mark.parametrize("cutout_outcome", [None, b"", RuntimeError("offline cutout unavailable")])
def test_missing_or_raising_cutout_falls_back_to_original_without_retry(studio, cutout_outcome):
    studio.layout_only.return_value = True
    studio.qc.side_effect = [(False, ["layout overflow"]), (True, [])]
    if isinstance(cutout_outcome, Exception):
        studio.cutout.side_effect = cutout_outcome
    else:
        studio.cutout.return_value = cutout_outcome

    assert studio.run() == (studio.fallback, False, studio.original)

    studio.cutout.assert_called_once_with(studio.raw)
    studio.compose.assert_called_once_with(studio.original, studio.copy, "offline-missing-backdrop")
    studio.render.assert_called_once()
    assert "marketing:headline_hero:local-fallback:original" in studio.notes


@pytest.mark.parametrize("phase", ["render", "overlay", "qc"])
def test_generation_overlay_or_qc_exception_never_retries(studio, phase):
    error = RuntimeError("offline unavailable")
    getattr(studio, phase).side_effect = error if phase != "qc" else [error, (True, [])]

    assert studio.run() == (studio.fallback, False, studio.original)

    studio.render.assert_called_once()
    studio.cutout.assert_not_called()
    studio.compose.assert_called_once_with(studio.original, studio.copy, "offline-missing-backdrop")
    if phase == "render":
        studio.persist.assert_not_called()
        studio.overlay.assert_not_called()
    else:
        studio.persist.assert_called_once()
        part = studio.persist.call_args.args[0][0]
        assert part.content == (studio.raw if phase == "overlay" else studio.candidate)
        assert part.library_only is True
        assert part.review_status == ""
        assert part.review_reason == ""


def test_empty_generation_falls_back_without_retry_or_empty_candidate_retention(studio):
    studio.render.return_value.content = b""

    assert studio.run() == (studio.fallback, False, studio.original)

    studio.render.assert_called_once()
    studio.overlay.assert_not_called()
    studio.persist.assert_not_called()
    studio.cutout.assert_not_called()


@pytest.mark.parametrize("persist_raises", [False, True])
def test_fallback_qc_failure_keeps_both_exact_failed_candidates(studio, persist_raises):
    studio.qc.side_effect = [(False, ["wrong product"]), (False, ["fallback illegible"])]
    if persist_raises:
        studio.persist.side_effect = OSError("offline library unavailable")

    assert studio.run() == (b"", False, studio.original)

    studio.render.assert_called_once()
    assert studio.persist.call_count == 2
    ai, local = [call.args[0][0] for call in studio.persist.call_args_list]
    _assert_rejected(ai, studio.candidate, "wrong product")
    _assert_rejected(local, studio.fallback, "fallback illegible")
    assert local.provider == "local-synthesis" and local.model == "studio-poster"


def test_qc_unavailable_is_retained_without_claiming_qc_failed(studio):
    studio.qc.side_effect = [
        (False, ["composed quality check unavailable"]),
        (False, ["composed quality check unavailable"]),
    ]

    assert studio.run() == (b"", False, studio.original)

    ai, local = [call.args[0][0] for call in studio.persist.call_args_list]
    assert ai.content == studio.candidate and local.content == studio.fallback
    assert ai.library_only and local.library_only
    assert ai.review_status == local.review_status == ""
    assert ai.review_reason == local.review_reason == ""


def test_candidate_persistence_failure_does_not_block_successful_fallback(studio):
    studio.qc.side_effect = [(False, ["wrong product identity"]), (True, [])]
    studio.persist.side_effect = OSError("offline library unavailable")

    assert studio.run() == (studio.fallback, False, studio.original)

    studio.render.assert_called_once()
    studio.compose.assert_called_once()
    assert studio.qc.call_count == 2
    assert "marketing:headline_hero:persist-failed:OSError" in studio.notes


def test_studio_skips_unreadable_reference_before_selecting_source(studio):
    studio.reference.side_effect = [b"", studio.original]

    assert studio.run(refs=["missing-ref", "offline-ref"]) == (studio.candidate, True, studio.raw)

    assert [call.args[0] for call in studio.reference.call_args_list] == ["missing-ref", "offline-ref"]
    assert studio.render.call_args.args[2][0] == "offline-ref"


def test_studio_without_source_never_renders_or_composes(studio):
    studio.reference.return_value = b""

    assert studio.run() == (b"", False, b"")

    studio.render.assert_not_called()
    studio.build.assert_not_called()
    studio.compose.assert_not_called()
    studio.persist.assert_not_called()


@pytest.mark.parametrize("tier,enabled,expected", [
    ("highest", True, "pro-特惠"),
    ("standard", True, "flash-特惠"),
    ("highest", False, "flash-特惠"),
])
@pytest.mark.parametrize("outcome", ["success", "failure", "empty"])
def test_marketing_render_single_attempt_never_switches_model_or_channel(monkeypatch, tier, enabled, expected, outcome):
    from wh_local.modules.product_processing import provider_config

    monkeypatch.setattr(provider_config, "marketing_image_models", lambda: ("pro-特惠", "flash-特惠"))
    service = object.__new__(ProductProcessingService)
    generate = Mock(return_value=SimpleNamespace(content=b"" if outcome == "empty" else b"generated"))
    if outcome == "failure":
        generate.side_effect = RuntimeError("model not granted")
    budget = ImageBudget(3)
    state = {"enabled": enabled, "image_budget": budget}
    notes = []
    if outcome == "failure":
        with pytest.raises(RuntimeError, match="model not granted"):
            service._marketing_render(SimpleNamespace(generate=generate), "prompt", ["ref"], notes, state,
                                      tier=tier, single_attempt=True)
    else:
        result = service._marketing_render(SimpleNamespace(generate=generate), "prompt", ["ref"], notes, state,
                                           tier=tier, single_attempt=True)
        assert result.content == (b"" if outcome == "empty" else b"generated")
    generate.assert_called_once_with(
        stage="marketing_studio_fusion", prompt="prompt", reference_values=["ref"],
        image_size="2048x2048", model_override=expected,
    )
    assert budget.used == (1 if outcome == "success" else 0)
    assert state["enabled"] is enabled
    assert not any("fallback" in note or "pro-unavailable" in note for note in notes)


@pytest.mark.parametrize("failure", [
    requests.ConnectionError("offline connection failed"),
    media_module.MediaProcessingError("offline upstream unavailable", status_code=503),
    media_module.MediaProcessingError("offline rate limit", status_code=429),
])
def test_studio_fusion_multiple_providers_submit_only_one_request(monkeypatch, failure):
    config = {
        "image": {"base_url": "https://primary.example/v1", "api_key": "offline-test",
                  "model": "primary-model", "reference_model": "primary-model"},
        "backup_image": {"base_url": "https://backup.example/v1", "api_key": "offline-test",
                         "model": "backup-model", "reference_model": "backup-model"},
        "limits": {"image_retry_attempts": 5, "image_provider_strategy": "primary_first"},
    }
    processor = media_module.ProductImageProcessor(lambda: config)
    references = [(b"ref", "source.png", "image/png"), (b"draft", "draft.png", "image/png"),
                  (b"backdrop", "backdrop.jpg", "image/jpeg")]
    load = Mock(return_value=references)
    request = Mock(side_effect=failure)
    monkeypatch.setattr(processor, "_load_references", load)
    monkeypatch.setattr(processor, "_request_edit", request)
    monkeypatch.setattr(media_module.time, "sleep", lambda _: None)
    assert len(processor._providers(config)) == 2

    with pytest.raises(media_module.MediaProcessingError) as caught:
        processor.generate(stage="marketing_studio_fusion", prompt="studio prompt",
                           reference_values=["source", "draft", "backdrop"], model_override="studio-model")

    request.assert_called_once()
    load.assert_called_once_with(["source", "draft", "backdrop"], limit=3)
    assert request.call_args.args[0]["name"].startswith("primary")
    assert request.call_args.args[2] == references
    assert request.call_args.kwargs["reference_model"] == "studio-model"
    assert request.call_args.kwargs["hedge_candidates"] is None
    assert request.call_args.kwargs["submit_budget"] is None
    assert caught.value.attempt_count == 1


@pytest.mark.parametrize("accepted", [True, False])
def test_generate_headline_branch_not_prefetched_retried_or_topped_up(studio, monkeypatch, accepted):
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.domain import image_budget, marketing_pipeline, white_main

    service = studio.service
    service.repository = SimpleNamespace(list_source_images=lambda **_: [])
    monkeypatch.setattr(service, "_marketing_media_processor", lambda: studio.processor)
    monkeypatch.setattr(service, "_marketing_pick_references", lambda *_, **__: ["offline-ref"])
    monkeypatch.setattr(service, "_marketing_category_id", lambda **_: "home_kitchen")
    monkeypatch.setattr(service, "_marketing_visual_design", lambda **_: {})
    monkeypatch.setattr(service, "_ensure_marketing_layout_plan", lambda *_, **__: {})
    monkeypatch.setattr(service, "_marketing_copy_set", lambda *_, **__: {"headline_hero": studio.copy})
    monkeypatch.setattr(service, "_marketing_judge_reference_urls", lambda *_: [])
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    monkeypatch.setattr(service, "_marketing_white_main_from_bytes", lambda *_: b"white-main")
    monkeypatch.setattr(service, "_marketing_reference_score", lambda *_: 1.0)
    monkeypatch.setattr(service, "_marketing_extra_white_mains", lambda **_: [])
    monkeypatch.setattr(service_module, "_white_frame_ok", lambda *_: True)
    monkeypatch.setattr(white_main, "white_background_main", lambda content, **_: content)
    budget = ImageBudget(20)
    monkeypatch.setattr(image_budget, "budget_for", lambda *_: budget)
    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", lambda **_: SimpleNamespace(
        complete=Mock(side_effect=AssertionError("must not request online vision"))))
    prefetch = Mock(side_effect=AssertionError("headline must not be prefetched"))
    generic_render = Mock(side_effect=AssertionError("headline must not use generic candidate rendering"))
    retry = Mock(side_effect=AssertionError("headline must not be retried or topped up"))
    monkeypatch.setattr(marketing_pipeline, "render_hero_block", prefetch)
    monkeypatch.setattr(marketing_pipeline, "render_blocks", generic_render)
    monkeypatch.setattr(service, "_marketing_candidate_attempt", retry)
    if not accepted:
        studio.qc.side_effect = [(False, ["wrong product"]), (False, ["fallback layout failure"])]
    studio.persist.side_effect = lambda parts, *_: ["preview:" + part.stage for part in parts]
    context, completion = {}, {}

    values, white_path = service._generate_marketing_images(
        11, 22, title="Plain product", category="Home", reference_urls=["offline-ref"],
        workspace_id="offline", templates=["headline_hero"], ai_notes=studio.notes,
        candidate_context_out=context, completion_out=completion,
    )

    assert values == (["preview:marketing_headline_hero"] if accepted else [])
    assert white_path == "preview:marketing_white_main"
    assert completion["completed"] == (["headline_hero"] if accepted else [])
    assert context["candidates"] == {}
    service._finish_marketing_candidates(context, values, completion)
    studio.render.assert_called_once()
    prefetch.assert_not_called()
    generic_render.assert_not_called()
    retry.assert_not_called()
    assert not any("hero-prefetch:headline_hero" in note for note in studio.notes)


@pytest.mark.parametrize("failure", [OSError("unreadable source"), ValueError("invalid source")])
def test_studio_skips_reference_read_exception(studio, failure):
    studio.reference.side_effect = [failure, studio.original]
    assert studio.run(refs=["broken-ref", "offline-ref"]) == (studio.candidate, True, studio.raw)
    assert studio.render.call_args.args[2][0] == "offline-ref"
    studio.render.assert_called_once()


def test_studio_type_detection_failure_does_not_block_fallback(studio, monkeypatch):
    studio.qc.side_effect = [(False, ["wrong product"]), (True, [])]
    monkeypatch.setattr(studio.service, "_detail_photo_type", Mock(side_effect=ValueError("invalid image")))
    assert studio.run() == (studio.fallback, False, studio.original)
    studio.compose.assert_called_once()
    studio.render.assert_called_once()
    assert "marketing:headline_hero:persist-failed:ValueError" in studio.notes


@pytest.mark.parametrize("issues,expected", [
    (["headline overlap"], True),
    (["headline overlaps the product"], True),
    (["text covers product"], True),
    (["文字遮挡商品"], True),
    (["headline overlaps the product and wrong product color"], False),
    (["headline overlap. Broken latch"], False),
    (["layout overflow"], True),
    (["text unreadable", "caption clipped"], True),
    (["标题文字重叠"], True),
    ([], False),
    (["wrong product identity"], False),
    (["headline overlap", "different color"], False),
    (["headline overlap and handle bent"], False),
    (["headline overlap; unexplained defect"], False),
    (["headline overlap and incorrect tint"], False),
    (["headline overlap, hallucinated shadow"], False),
    (["text unreadable and product shape changed"], False),
    (["physical label unreadable"], False),
    (["product cropped"], False),
    (["composed quality check unavailable"], False),
    (["invalid quality check response"], False),
    (["unexpected issue"], False),
])
def test_real_studio_layout_only_is_conservative(issues, expected):
    from wh_local.modules.product_processing.domain.studio_poster import studio_failure_is_layout_only
    assert studio_failure_is_layout_only(issues) is expected


def _studio_test_photo(size=(240, 480)):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", size, "#e1e5d9")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0] - 1, size[1] - 1), outline="red", width=12)
    draw.rectangle((size[0] // 3, size[1] // 3, size[0] * 2 // 3, size[1] * 2 // 3), fill="blue")
    draw.text((size[0] // 3, size[1] // 2), "REAL LABEL", fill="white")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def test_real_studio_draft_contains_full_original_and_is_png():
    from PIL import Image
    from wh_local.modules.product_processing.domain.studio_poster import build_studio_draft
    content = build_studio_draft(_studio_test_photo(), "porcelain_sweep")
    assert content.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(content)) as image:
        assert image.size == (1600, 1600)
        assert image.getpixel((800, 10)) == (255, 0, 0)
        assert image.getpixel((800, 1590)) == (255, 0, 0)
        assert image.getpixel((405, 800)) == (255, 0, 0)
        assert image.getpixel((1195, 800)) == (255, 0, 0)
        assert image.getpixel((800, 600)) == (0, 0, 255)


@pytest.mark.parametrize("size", [(240, 480), (480, 240)])
@pytest.mark.parametrize("function", ["overlay_studio_copy", "compose_studio_fallback"])
def test_real_studio_pil_composition_preserves_full_photo_right_of_copy(monkeypatch, size, function):
    from PIL import Image
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    monkeypatch.setattr(html_composer, "html_layout_enabled", lambda: False)
    source = _studio_test_photo(size)
    content = getattr(studio_poster, function)(
        source, MarketingCopy("STUDIO TITLE", "Physical labels retained"), "porcelain_sweep",
    )
    with Image.open(BytesIO(content)) as image:
        assert image.size == (1600, 1600) and image.format == "JPEG"
        pixels = image.load()
        red = [(x, y) for y in range(1600) for x in range(0, 1600, 8)
               if pixels[x, y][0] > 190 and pixels[x, y][1] < 60 and pixels[x, y][2] < 60]
        assert red
        xs, ys = zip(*red)
        assert min(xs) >= 680
        assert max(xs) > 1400
        assert max(ys) - min(ys) > 400
        blue_count = sum(1 for y in range(1600) for x in range(680, 1600, 8)
                         if pixels[x, y][2] > 180 and pixels[x, y][0] < 70)
        assert blue_count > 1000
        dark_copy_pixels = sum(
            1 for y in range(300, 1300, 3) for x in range(80, 680, 3)
            if max(pixels[x, y]) < 130
        )
        assert dark_copy_pixels > 100


@pytest.mark.parametrize("outcome", ["success", "empty", "exception"])
def test_real_studio_reuses_html_composer_and_pil_on_browser_failure(monkeypatch, outcome):
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    renderer = Mock(return_value=b"html-result" if outcome == "success" else b"")
    if outcome == "exception":
        renderer.side_effect = RuntimeError("browser unavailable")
    monkeypatch.setattr(html_composer, "html_layout_enabled", lambda: True)
    monkeypatch.setattr(html_composer, "render_studio", renderer)
    source = _studio_test_photo()
    result = studio_poster.overlay_studio_copy(source, MarketingCopy("TITLE", "Caption"), "porcelain_sweep")
    renderer.assert_called_once_with(hero=source, headline="TITLE", subline="Caption",
                                     layout="copy_left", backdrop="porcelain_sweep")
    assert result == b"html-result" if outcome == "success" else result.startswith(b"\xff\xd8")
