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
    layout_issue = Mock(return_value="")
    cutout = Mock(return_value=b"isolated-ai-product")
    monkeypatch.setattr(layout_variants, "studio_backdrop", lambda _: "offline-missing-backdrop")
    monkeypatch.setattr(studio_poster, "build_studio_draft", build)
    monkeypatch.setattr(studio_poster, "overlay_studio_fusion", overlay)
    monkeypatch.setattr(studio_poster, "compose_studio_fallback", compose)
    monkeypatch.setattr(studio_poster, "studio_failure_is_layout_only", layout_only)
    monkeypatch.setattr(studio_poster, "studio_fusion_layout_issue", layout_issue)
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
            variant_seed=37, render_state=state, retry_state=state, tier="highest", task_id=11, draft_id=22,
            workspace_id="offline", ai_notes=notes,
        )
        kwargs.update(overrides)
        return service._marketing_studio_once(**kwargs)

    return SimpleNamespace(
        service=service, original=original, raw=raw, candidate=candidate, fallback=fallback,
        copy=copy, notes=notes, processor=processor, state=state, reference=reference,
        render=render, qc=qc, persist=persist, build=build, overlay=overlay, compose=compose,
        layout_only=layout_only, layout_issue=layout_issue, cutout=cutout, run=run, poster=studio_poster,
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
    assert studio.render.call_count == 1
    assert "marketing:headline_hero:candidate:1:fusion-image-generated" in studio.notes
    assert "marketing:headline_hero:layout-check:1:pass" in studio.notes
    assert studio.render.call_args_list[0].args[:3] == (
        studio.processor, studio.poster.STUDIO_FUSION_PROMPT,
        ["offline-ref", "data:image/png;base64," + base64.b64encode(b"studio-draft").decode("ascii")],
    )
    assert studio.render.call_args_list[0].kwargs == {"tier": "highest"}
    studio.overlay.assert_called_once_with(studio.raw, studio.copy, "offline-missing-backdrop")
    studio.qc.assert_called_once_with(
        studio.candidate, ["judge-ref"], "headline_hero", "S2", studio.notes,
        people_ok=False, usage_action="",
    )
    studio.persist.assert_not_called()
    studio.compose.assert_not_called()
    studio.cutout.assert_not_called()
    studio.layout_issue.assert_called_once_with(studio.raw)


def test_studio_prepared_candidate_skips_first_render_when_batch_passes(studio):
    prepared = studio.service._marketing_studio_prepare(
        processor=studio.processor, refs=["offline-ref"], copy=studio.copy,
        variant_seed=37, render_state=studio.state, tier="highest",
        task_id=11, draft_id=22, workspace_id="offline", ai_notes=studio.notes,
    )

    assert prepared and prepared["candidate"] == studio.candidate
    assert studio.render.call_count == 1
    assert studio.qc.call_count == 0
    assert studio.run(prepared=prepared, prepared_verdict=(True, [])) == (
        studio.candidate, True, studio.raw,
    )
    assert studio.render.call_count == 1
    assert studio.qc.call_count == 0
    assert "marketing:headline_hero:candidate:1:pass" in studio.notes


def test_studio_prepared_candidate_resumes_second_attempt_when_batch_fails(studio):
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.return_value = (True, [])
    prepared = studio.service._marketing_studio_prepare(
        processor=studio.processor, refs=["offline-ref"], copy=studio.copy,
        variant_seed=37, render_state=studio.state, tier="highest",
        task_id=11, draft_id=22, workspace_id="offline", ai_notes=studio.notes,
    )

    assert prepared and prepared["candidate"] == studio.candidate
    result = studio.run(prepared=prepared, prepared_verdict=(False, ["wrong product identity"]))

    assert result == (b"second-overlaid-candidate", True, b"second-ai-photo")
    assert studio.render.call_count == 2
    studio.qc.assert_called_once_with(
        b"second-overlaid-candidate", ["judge-ref"], "headline_hero", "S2", studio.notes,
        people_ok=False, usage_action="",
    )
    assert "marketing:headline_hero:candidate:1:fail" in studio.notes
    assert "marketing:headline_hero:candidate:2:pass" in studio.notes


def test_studio_layout_rejection_retains_raw_and_tries_second_candidate(studio):
    studio.layout_issue.side_effect = ["studio fusion product intrudes into left copy zone", ""]

    assert studio.run() == (studio.candidate, True, studio.raw)

    assert studio.render.call_count == 2
    studio.overlay.assert_called_once_with(studio.raw, studio.copy, "offline-missing-backdrop")
    studio.qc.assert_called_once_with(
        studio.candidate, ["judge-ref"], "headline_hero", "S2", studio.notes,
        people_ok=False, usage_action="",
    )
    studio.cutout.assert_not_called()
    studio.persist.assert_called_once()
    part = studio.persist.call_args.args[0][0]
    assert part.content == studio.raw and part.stage == "marketing_rejected"
    assert part.review_status == "qc_failed"
    assert part.review_reason == "studio fusion product intrudes into left copy zone"
    assert "marketing:headline_hero:layout-check-rejected:studio fusion product intrudes into left copy zone" in studio.notes
    assert "marketing:headline_hero:candidate:1:layout-rejected" in studio.notes
    assert "marketing:headline_hero:candidate:2:pass" in studio.notes


def test_studio_layout_rejection_without_cutout_uses_raw_rescue_left_copy(studio):
    studio.layout_issue.return_value = "studio fusion product bounds unavailable"
    studio.cutout.return_value = None

    assert studio.run() == (b"ai-photo-with-local-headline", False, studio.raw)

    assert studio.render.call_count == 2
    studio.overlay.assert_called_once_with(studio.raw, studio.copy, "offline-missing-backdrop")
    studio.qc.assert_called_once()
    studio.compose.assert_not_called()
    assert studio.cutout.call_count == 3
    assert studio.persist.call_count == 2
    assert all(call.args[0][0].stage == "marketing_rejected" for call in studio.persist.call_args_list)
    assert studio.notes.count(
        "marketing:headline_hero:layout-check-rejected:studio fusion product bounds unavailable"
    ) == 2
    assert "marketing:headline_hero:candidate:1:layout-rejected" in studio.notes
    assert "marketing:headline_hero:candidate:2:layout-rejected" in studio.notes
    assert "marketing:headline_hero:candidates-exhausted:2" in studio.notes
    assert any(note == "marketing:headline_hero:candidate:1:source=ai-fusion-photo" for note in studio.notes)
    assert "marketing:headline_hero:raw-rescue:pass" in studio.notes
    assert "marketing:headline_hero:raw-rescue-fallback" in studio.notes


def test_bounds_unavailable_layout_rejection_recovers_from_rescue_hero_cutout(studio):
    studio.layout_issue.return_value = "studio fusion product bounds unavailable"
    studio.cutout.side_effect = [None, None, b"rescue-hero-cutout"]
    studio.qc.return_value = (True, [])

    assert studio.run(rescue_refs=[b"approved-hero"]) == (
        studio.fallback, False, b"rescue-hero-cutout",
    )

    assert studio.cutout.call_count == 3
    assert studio.cutout.call_args_list[2].args == (b"approved-hero",)
    studio.compose.assert_called_once_with(
        b"rescue-hero-cutout", studio.copy, "offline-missing-backdrop",
    )
    assert "marketing:headline_hero:local-fallback:approved-hero-subject" in studio.notes


def test_product_identity_failure_retries_once_and_never_composes_original(studio):
    issues = ["wrong product identity", "different color"]
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [(False, issues), (False, issues)]

    assert studio.run() == (b"", False, b"")

    assert studio.render.call_count == 2
    studio.cutout.assert_not_called()
    studio.compose.assert_not_called()
    assert studio.persist.call_count == 2
    retained = [call.args[0][0] for call in studio.persist.call_args_list]
    assert [part.content for part in retained] == [studio.candidate, b"second-overlaid-candidate"]
    assert all(part.stage == "marketing_rejected" for part in retained)
    assert [call.args[0] for call in studio.qc.call_args_list] == [studio.candidate, b"second-overlaid-candidate"]
    assert "marketing:headline_hero:candidates-exhausted:2" in studio.notes
    assert "marketing:headline_hero:local-fallback:skipped-no-cutout" in studio.notes


def test_two_layout_failures_use_only_a_successful_cutout_fallback(studio):
    studio.layout_only.return_value = True
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [(False, ["headline overlap"]), (False, ["headline clipped"]), (True, [])]

    assert studio.run() == (studio.fallback, False, b"isolated-ai-product")

    studio.cutout.assert_called_once_with(studio.raw)
    studio.compose.assert_called_once_with(b"isolated-ai-product", studio.copy, "offline-missing-backdrop")
    assert studio.render.call_count == 2
    assert "marketing:headline_hero:local-fallback:ai-subject" in studio.notes


@pytest.mark.parametrize("cutout_outcome", [None, b"", RuntimeError("offline cutout unavailable")])
def test_missing_or_raising_cutout_skips_local_fallback(studio, cutout_outcome):
    studio.layout_only.return_value = True
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [(False, ["layout overflow"]), (False, ["caption clipped"])]
    if isinstance(cutout_outcome, Exception):
        studio.cutout.side_effect = cutout_outcome
    else:
        studio.cutout.return_value = cutout_outcome

    assert studio.run() == (b"", False, b"")

    assert studio.cutout.call_count == 3
    studio.compose.assert_not_called()
    studio.render.assert_called()
    assert "marketing:headline_hero:local-fallback:skipped-no-cutout" in studio.notes


def test_layout_failures_fall_back_to_reference_cutout_when_ai_cutouts_unavailable(studio):
    studio.layout_issue.return_value = "studio fusion product intrudes into left copy zone"
    studio.layout_only.return_value = True
    studio.cutout.side_effect = [None, None, b"reference-isolated-product"]
    studio.qc.return_value = (True, [])

    assert studio.run() == (studio.fallback, False, b"reference-isolated-product")

    assert studio.cutout.call_count == 3
    assert studio.cutout.call_args_list[0].args == (studio.raw,)
    assert studio.cutout.call_args_list[2].args == (studio.original,)
    studio.compose.assert_called_once_with(
        b"reference-isolated-product", studio.copy, "offline-missing-backdrop",
    )
    assert "marketing:headline_hero:local-fallback:reference-subject" in studio.notes


def test_layout_failures_recover_reference_cutout_after_white_padding(studio, monkeypatch):
    from wh_local.modules.product_processing.domain import dimension_source_reuse

    studio.layout_issue.return_value = "studio fusion product intrudes into left copy zone"
    studio.layout_only.return_value = True
    studio.cutout.side_effect = [None, None, None, b"padded-reference-product"]
    monkeypatch.setattr(
        dimension_source_reuse, "clean_product_canvas",
        lambda *_args, **_kwargs: b"padded-white-background",
    )
    studio.qc.return_value = (True, [])

    assert studio.run() == (studio.fallback, False, b"padded-reference-product")

    assert studio.cutout.call_count == 4
    assert studio.cutout.call_args_list[3].args == (b"padded-white-background",)
    assert "marketing:headline_hero:local-fallback:padded-reference-subject" in studio.notes


def test_layout_failures_prefer_rescue_hero_cutout_over_original_reference(studio):
    studio.layout_issue.return_value = "studio fusion product intrudes into left copy zone"
    studio.layout_only.return_value = True
    studio.cutout.side_effect = [None, None, b"approved-hero-cutout"]
    studio.qc.return_value = (True, [])

    result = studio.run(rescue_refs=[b"approved-hero-bytes"])

    assert result == (studio.fallback, False, b"approved-hero-cutout")
    assert studio.cutout.call_count == 3
    assert studio.cutout.call_args_list[2].args == (b"approved-hero-bytes",)
    studio.compose.assert_called_once_with(
        b"approved-hero-cutout", studio.copy, "offline-missing-backdrop",
    )
    assert "marketing:headline_hero:local-fallback:approved-hero-subject" in studio.notes


@pytest.mark.parametrize("phase", ["render", "overlay", "qc"])
def test_generation_overlay_or_qc_failure_uses_second_candidate_then_stops(studio, phase):
    error = RuntimeError("offline unavailable")
    if phase == "render":
        studio.render.side_effect = [error, error]
    else:
        studio.render.side_effect = [
            SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
            SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
        ]
        if phase == "overlay":
            studio.overlay.side_effect = [error, b"second-overlaid-candidate"]
            studio.qc.return_value = (False, ["identity mismatch"])
        else:
            studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
            studio.qc.side_effect = [error, (False, ["identity mismatch"])]

    assert studio.run() == (b"", False, b"")

    assert studio.render.call_count == 2
    studio.cutout.assert_not_called()
    studio.compose.assert_not_called()
    assert "marketing:headline_hero:local-fallback:skipped-no-cutout" in studio.notes


def test_empty_generation_uses_second_candidate_then_fails_without_local_fallback(studio):
    studio.render.side_effect = [
        SimpleNamespace(content=b"", provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"", provider="offline-provider", model="offline-model"),
    ]

    assert studio.run() == (b"", False, b"")

    assert studio.render.call_count == 2
    studio.overlay.assert_not_called()
    studio.persist.assert_not_called()
    studio.cutout.assert_not_called()
    studio.compose.assert_not_called()


@pytest.mark.parametrize("persist_raises", [False, True])
def test_failed_candidates_are_retained_and_original_fallback_is_forbidden(studio, persist_raises):
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [(False, ["wrong product"]), (False, ["another product mismatch"])]
    if persist_raises:
        studio.persist.side_effect = OSError("offline library unavailable")

    assert studio.run() == (b"", False, b"")

    assert studio.render.call_count == 2
    assert studio.persist.call_count == (2 if not persist_raises else 2)
    retained = [call.args[0][0] for call in studio.persist.call_args_list]
    assert [part.content for part in retained] == [studio.candidate, b"second-overlaid-candidate"]
    assert all(part.stage == "marketing_rejected" for part in retained)
    studio.compose.assert_not_called()
    studio.cutout.assert_not_called()


def test_qc_unavailable_keeps_candidates_pending_and_skips_local_fallback(studio):
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [
        (False, ["composed quality check unavailable"]),
        (False, ["composed quality check unavailable"]),
    ]

    assert studio.run() == (b"", False, b"")

    ai, second = [call.args[0][0] for call in studio.persist.call_args_list]
    assert ai.content == studio.candidate and second.content == b"second-overlaid-candidate"
    assert ai.library_only and second.library_only
    assert ai.review_status == second.review_status == ""
    assert ai.review_reason == second.review_reason == ""
    studio.compose.assert_not_called()


def test_candidate_persistence_failure_does_not_block_second_ai_candidate(studio):
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]
    studio.qc.side_effect = [(False, ["wrong product identity"]), (True, [])]
    studio.persist.side_effect = OSError("offline library unavailable")

    assert studio.run() == (b"second-overlaid-candidate", True, b"second-ai-photo")

    studio.render.assert_called()
    studio.compose.assert_not_called()
    assert studio.qc.call_count == 2
    studio.persist.assert_called_once()
    part = studio.persist.call_args.args[0][0]
    assert part.content == studio.candidate and part.stage == "marketing_rejected"
    assert "marketing:headline_hero:candidate:2:pass" in studio.notes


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
    assert studio.render.call_count == (1 if accepted else 2)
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


def test_studio_type_detection_failure_keeps_ai_candidate_and_does_not_compose_original(studio, monkeypatch):
    studio.qc.side_effect = [(False, ["wrong product"]), (True, [])]
    monkeypatch.setattr(studio.service, "_detail_photo_type", Mock(side_effect=ValueError("invalid image")))
    studio.render.side_effect = [
        SimpleNamespace(content=studio.raw, provider="offline-provider", model="offline-model"),
        SimpleNamespace(content=b"second-ai-photo", provider="offline-provider", model="offline-model"),
    ]
    studio.overlay.side_effect = [studio.candidate, b"second-overlaid-candidate"]

    assert studio.run() == (b"second-overlaid-candidate", True, b"second-ai-photo")

    studio.compose.assert_not_called()
    assert studio.render.call_count == 2
    assert not any("local-fallback:original" in note for note in studio.notes)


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


def _transparent_test_product(size=(240, 480)):
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0] - 1, size[1] - 1), outline=(255, 0, 0, 255), width=12)
    draw.rectangle((size[0] // 3, size[1] // 3, size[0] * 2 // 3, size[1] * 2 // 3), fill=(0, 0, 255, 255))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def test_real_studio_draft_places_isolated_product_on_right_with_empty_left(monkeypatch):
    from PIL import Image
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    monkeypatch.setattr(html_composer, "studio_product_cutout", lambda _: _transparent_test_product())
    content = studio_poster.build_studio_draft(_studio_test_photo(), "porcelain_sweep")
    assert content.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(content)) as image:
        assert image.size == (1600, 1600)
        pixels = image.load()
        reds = [(x, y) for y in range(0, 1600, 8) for x in range(0, 1600, 8)
                if pixels[x, y][0] > 190 and pixels[x, y][1] < 60 and pixels[x, y][2] < 60]
        assert reds
        assert min(x for x, _ in reds) >= 800
        assert max(x for x, _ in reds) <= 1560
        assert min(y for _, y in reds) >= 100 and max(y for _, y in reds) <= 1500
        assert not any(pixels[x, y][0] > 190 and pixels[x, y][1] < 60 and pixels[x, y][2] < 60
                       for y in range(0, 1600, 8) for x in range(0, 620, 8))


def test_real_studio_draft_falls_back_to_original_on_right(monkeypatch):
    from PIL import Image
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    monkeypatch.setattr(html_composer, "studio_product_cutout", lambda _: None)
    content = studio_poster.build_studio_draft(_studio_test_photo(), "porcelain_sweep")
    with Image.open(BytesIO(content)) as image:
        assert image.size == (1600, 1600)
        pixels = image.load()
        reds = [(x, y) for y in range(0, 1600, 8) for x in range(0, 1600, 8)
                if pixels[x, y][0] > 190 and pixels[x, y][1] < 60 and pixels[x, y][2] < 60]
        assert reds and min(x for x, _ in reds) >= 800


@pytest.mark.parametrize("bounds,expected_issue", [
    ((.52, .11, .94, .93), False),
    ((.44, .10, .94, .90), False),
    ((.42, .10, .98, .90), False),
    ((.44, .52, .94, .88), True),
    ((.44, .12, .94, .48), True),
    ((.30, .10, .85, .90), True),
    ((.44, .10, .70, .90), True),
    ((.42, .10, .99, .90), True),
    ((.42, .10, .94, .995), True),
    (None, True),
])
def test_studio_fusion_layout_gate_requires_right_product_and_empty_left(monkeypatch, bounds, expected_issue):
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    monkeypatch.setattr(html_composer, "studio_subject_bounds", lambda _: bounds)
    issue = studio_poster.studio_fusion_layout_issue(b"raw")
    assert bool(issue) is expected_issue


def test_studio_copy_left_centers_product_vertically_in_html():
    from wh_local.modules.product_processing.domain.html_composer import build_studio_html
    html = build_studio_html(
        hero=_studio_test_photo(), headline="One Tool", subline="Comfortable",
        layout="copy_left", backdrop="porcelain_sweep",
    )
    assert 'class="studio copy_left"' in html
    assert ".copy_left .studio-photo {object-position:center center}" in html


def test_studio_fusion_layout_html_is_full_bleed_without_photo_frame():
    from wh_local.modules.product_processing.domain.html_composer import build_studio_html
    html = build_studio_html(
        hero=_studio_test_photo(), headline="One Tool", subline="Comfortable",
        layout="fusion_copy_left", backdrop="blue_hour",
    )
    assert 'class="studio fusion_copy_left"' in html
    assert html.count("<img ") == 0
    assert 'class="studio-figure"' not in html
    assert "studio-backdrops/blue_hour" not in html
    assert "transform:translateY(-50%)" in html
    assert 'background:center / cover no-repeat url("data:image/png;base64,' in html


def test_real_studio_fusion_overlay_uses_full_bleed_html(monkeypatch):
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    renderer = Mock(return_value=b"html-fusion")
    monkeypatch.setattr(html_composer, "html_layout_enabled", lambda: True)
    monkeypatch.setattr(html_composer, "render_studio", renderer)
    raw = _studio_test_photo()
    result = studio_poster.overlay_studio_fusion(raw, MarketingCopy("FUSION TITLE", "Caption"), "blue_hour")
    renderer.assert_called_once_with(
        hero=raw, headline="FUSION TITLE", subline="Caption",
        layout="fusion_copy_left", backdrop="blue_hour",
    )
    assert result == b"html-fusion"


def test_real_studio_fusion_overlay_pil_keeps_raw_photo_full_bleed(monkeypatch):
    from PIL import Image
    from wh_local.modules.product_processing.domain import html_composer, studio_poster
    monkeypatch.setattr(html_composer, "html_layout_enabled", lambda: False)
    content = studio_poster.overlay_studio_fusion(
        _studio_test_photo((480, 480)), MarketingCopy("FUSION TITLE", "Caption"), "porcelain_sweep",
    )
    with Image.open(BytesIO(content)) as image:
        assert image.size == (1600, 1600) and image.format == "JPEG"
        pixels = image.load()
        r, g, b = pixels[1300, 80]
        assert abs(r - 225) < 20 and abs(g - 229) < 20 and abs(b - 217) < 20
        blue_count = sum(
            1 for y in range(400, 1200, 4) for x in range(400, 1200, 4)
            if pixels[x, y][2] > 170 and pixels[x, y][0] < 80
        )
        assert blue_count > 100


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
