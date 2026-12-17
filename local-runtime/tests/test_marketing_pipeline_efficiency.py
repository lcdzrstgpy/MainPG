"""P1 效率优化回归：品类规则短路/缓存、Pro 熔断判定与任务级切换。"""

from __future__ import annotations

from types import SimpleNamespace

from wh_local.modules.product_processing import service as service_module
from wh_local.modules.product_processing.service import ProductProcessingService


def _service() -> ProductProcessingService:
    return object.__new__(ProductProcessingService)


def test_category_rule_high_confidence_skips_vision(monkeypatch) -> None:
    service = _service()
    calls = {"vision": 0}

    def fake_vision(**_kwargs):
        calls["vision"] += 1
        return "home_kitchen", "high"

    monkeypatch.setattr(service, "_marketing_vision_category", fake_vision)
    notes: list[str] = []
    chosen = service._marketing_category_id(
        title="专业省力钳子",
        category="工具与五金",
        reference_urls=["https://img.example/a.jpg"],
        ai_notes=notes,
    )
    assert chosen == "hand_tools"
    assert calls["vision"] == 0
    assert any(note.endswith(":rule-high") for note in notes)


def test_category_cache_reuses_vision_result_for_same_category(monkeypatch) -> None:
    service = _service()
    calls = {"vision": 0}

    def fake_vision(**_kwargs):
        calls["vision"] += 1
        return "home_kitchen", "high"

    monkeypatch.setattr(service, "_marketing_vision_category", fake_vision)
    first_notes: list[str] = []
    second_notes: list[str] = []
    first = service._marketing_category_id(
        title="多功能整理筐",
        category="家居与厨房",
        reference_urls=["https://img.example/a.jpg"],
        ai_notes=first_notes,
    )
    second = service._marketing_category_id(
        title="可折叠整理筐",
        category="家居与厨房",
        reference_urls=["https://img.example/b.jpg"],
        ai_notes=second_notes,
    )
    assert first == second == "home_kitchen"
    assert calls["vision"] == 1
    assert any(note.endswith(":cache") for note in second_notes)


def test_pro_unavailable_marker_detection() -> None:
    assert service_module._pro_unavailable_error(RuntimeError("model not granted for this key"))
    assert service_module._pro_unavailable_error(RuntimeError("unsupported model: seedream-pro"))
    # 内容审核类不能熔断：换一张候选通常就过了
    assert not service_module._pro_unavailable_error(RuntimeError("content policy violation"))


def test_standard_tier_uses_flash_directly() -> None:
    from wh_local.modules.product_processing.provider_config import (
        MARKETING_IMAGE_MODEL_FALLBACK,
    )

    service = _service()
    seen_models: list[str] = []

    class FakeProcessor:
        def generate(self, **kwargs):
            seen_models.append(str(kwargs.get("model_override") or ""))
            return SimpleNamespace(content=b"image", model=kwargs.get("model_override"))

    notes: list[str] = []
    result = service._marketing_render(
        FakeProcessor(), "prompt", ["ref"], notes, {"enabled": True}, tier="standard"
    )

    assert result.content == b"image"
    # 标准档不尝试 Pro，直接 Flash，也不触发熔断逻辑。
    assert seen_models == [MARKETING_IMAGE_MODEL_FALLBACK]
    assert any(note.endswith(MARKETING_IMAGE_MODEL_FALLBACK) for note in notes)


def test_pro_circuit_opens_after_first_unavailable_error() -> None:
    from wh_local.modules.product_processing.provider_config import (
        MARKETING_IMAGE_MODEL_FALLBACK,
        MARKETING_IMAGE_MODEL_PRO,
    )

    service = _service()
    seen_models: list[str] = []
    class FakeProcessor:
        def generate(self, **kwargs):
            seen_models.append(str(kwargs.get("model_override") or "default"))
            if kwargs.get("model_override") == MARKETING_IMAGE_MODEL_PRO:
                raise RuntimeError("model not granted for this batch")
            return SimpleNamespace(content=b"default-image")

    processor = FakeProcessor()
    state = {"enabled": True}
    notes: list[str] = []

    first = service._marketing_render(
        processor, "prompt", ["ref"], notes, state
    )
    assert first.content == b"default-image"
    assert state["enabled"] is False
    assert any(note == "marketing:pro-circuit-open" for note in notes)

    second = service._marketing_render(processor, "prompt", ["ref"], notes, state)
    assert second.content == b"default-image"
    # 第一次：Pro 失败 → 显式回落 Flash；第二次：熔断后直接 Flash。
    assert seen_models == [
        MARKETING_IMAGE_MODEL_PRO,
        MARKETING_IMAGE_MODEL_FALLBACK,
        MARKETING_IMAGE_MODEL_FALLBACK,
    ]


def test_channel_backup_model_swaps_channel_suffix() -> None:
    """特惠→稳定：同款模型只换渠道后缀；没有后缀就没有渠道备链。"""
    from wh_local.modules.product_processing.provider_config import channel_backup_model

    assert channel_backup_model("gpt-image-2.6-flare-特惠") == "gpt-image-2.6-flare-稳定"
    assert channel_backup_model("gpt-image-2.6-sunburst-特惠") == "gpt-image-2.6-sunburst-稳定"
    assert channel_backup_model("doubao-seedream-5-0-flash-260915") == ""
    assert channel_backup_model("gpt-image-2.6-flare-稳定") == ""


def test_marketing_render_prefers_tehui_channel_then_stable(monkeypatch) -> None:
    """渠道兜底：优先特惠，连接失败换同款稳定渠道再试（用户要求）。"""
    from wh_local.modules.product_processing import provider_config

    monkeypatch.setattr(
        provider_config,
        "MARKETING_IMAGE_MODEL_FALLBACK",
        "gpt-image-2.6-flare-特惠",
    )
    service = _service()
    seen_models: list[str] = []

    class FakeProcessor:
        def generate(self, **kwargs):
            model = str(kwargs.get("model_override") or "")
            seen_models.append(model)
            if model.endswith("特惠"):
                raise RuntimeError("connection reset by peer")
            return SimpleNamespace(content=b"stable-image", model=model)

    notes: list[str] = []
    result = service._marketing_render(
        FakeProcessor(), "prompt", ["ref"], notes, {"enabled": True}, tier="standard"
    )
    assert result.content == b"stable-image"
    assert seen_models == ["gpt-image-2.6-flare-特惠", "gpt-image-2.6-flare-稳定"]
    assert any("marketing:model-channel-fallback:" in note for note in notes)
    assert any(note.endswith("gpt-image-2.6-flare-稳定") for note in notes)


def _topup_context(used=12, *, details=0):
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    budget = ImageBudget()
    for _ in range(used):
        assert budget.try_reserve()
    return dict(
        enabled=True, image_budget=budget, ai_notes=[], task_id=1, workspace_id="local",
        selected=["infographic_details"],
        candidates={"infographic_details": {"plan": SimpleNamespace(details=details)}},
        winners={"infographic_details": (b"old", "old-url")},
    )


def test_single_topup_twelve_to_fourteen_and_replaces_only_winners(monkeypatch):
    service = _service()
    context = _topup_context()
    carousel = ["old-url", "white-url", "person-not-in-carousel"]
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    attempts = []

    def candidate(ctx, template):
        assert ctx["image_budget"].try_reserve()
        attempts.append(template)
        return "new-url" if len(attempts) == 2 else ""

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    service._finish_marketing_candidates(context, carousel, {})
    assert context["image_budget"].used == 14
    assert len(attempts) == 2
    assert carousel == ["new-url", "white-url", "person-not-in-carousel"]


def test_single_topup_already_fourteen_does_not_generate(monkeypatch):
    service = _service()
    context = _topup_context(14)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    monkeypatch.setattr(service, "_marketing_candidate_attempt", lambda *_: (_ for _ in ()).throw(AssertionError()))
    service._finish_marketing_candidates(context, ["old-url"], {})
    assert context["image_budget"].used == 14


def test_single_topup_repairs_first_and_releases_protection(monkeypatch):
    service = _service()
    context = _topup_context(12)
    budget = context["image_budget"]
    budget.protect("auto-detail", 2)
    budget.protect("auto-person", 2)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    seen = []

    def repair():
        assert budget.remaining == budget.total - 12
        seen.append("detail")
        assert budget.try_reserve()
        return True

    def candidate(*_):
        seen.append("candidate")
        assert budget.try_reserve()
        return ""

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    service._finish_marketing_candidates(context, ["old-url"], {}, {"detail": repair})
    assert seen == ["detail", "candidate"]
    assert budget.used == 14


def test_single_topup_missing_layout_can_repair_after_target_but_not_exceed_cap(monkeypatch):
    service = _service()
    from wh_local.modules.product_processing.domain.image_budget import MARKETING_IMAGE_BUDGET

    context = _topup_context(MARKETING_IMAGE_BUDGET - 1)
    context["winners"] = {}
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)

    def candidate(ctx, _):
        assert ctx["image_budget"].try_reserve()
        assert not ctx["image_budget"].try_reserve()
        return "fixed-url"

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    carousel, completion = [], {}
    service._finish_marketing_candidates(context, carousel, completion)
    assert context["image_budget"].used == MARKETING_IMAGE_BUDGET
    assert carousel == ["fixed-url"]
    assert completion["completed"] == ["infographic_details"]


def test_single_topup_attempts_each_missing_layout_once_before_repairs(monkeypatch):
    service = _service()
    context = _topup_context(14)
    context["candidates"].update({
        "infographic_hero": {"plan": SimpleNamespace(details=3)},
        "feature_cards": {"plan": SimpleNamespace(details=2)},
    })
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    attempts = []

    def candidate(ctx, template):
        assert ctx["image_budget"].try_reserve()
        attempts.append(template)
        return template + "-url" if template == "infographic_hero" else ""

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    carousel = ["old-url"]
    completion = {"completed": ["infographic_details"]}
    service._finish_marketing_candidates(context, carousel, completion)

    assert attempts == ["infographic_hero", "feature_cards"]
    assert context["image_budget"].used == 16
    assert carousel == ["infographic_hero-url", "old-url"]
    assert completion["completed"] == ["infographic_details", "infographic_hero"]
    assert context["ai_notes"][-1] == "marketing:topup:stop:target:16/14"


def test_single_topup_can_reuse_studio_photo_for_missing_layouts_at_cap(monkeypatch):
    service = _service()
    from wh_local.modules.product_processing.domain.image_budget import MARKETING_IMAGE_BUDGET

    context = _topup_context(MARKETING_IMAGE_BUDGET)
    context["candidates"]["headline_hero"] = {"plan": SimpleNamespace(details=0)}
    context["candidates"]["feature_cards"] = {"plan": SimpleNamespace(details=3)}
    context["winners"]["infographic_hero"] = (b"verified-photo", "studio-url")
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)

    def candidate(ctx, template, *, studio_hero):
        assert ctx["image_budget"].remaining == 0
        assert studio_hero == b"verified-photo"
        return template + "-url"

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    carousel = ["studio-url", "old-url"]
    completion = {"completed": ["infographic_hero", "infographic_details"]}
    service._finish_marketing_candidates(context, carousel, completion)

    assert carousel == ["studio-url", "old-url", "headline_hero-url", "feature_cards-url"]
    assert completion["completed"][-2:] == ["headline_hero", "feature_cards"]
    assert "marketing:topup:feature_cards:reused-studio" in context["ai_notes"]


def test_single_topup_reuses_studio_repaired_on_last_request(monkeypatch):
    service = _service()
    from wh_local.modules.product_processing.domain.image_budget import MARKETING_IMAGE_BUDGET

    context = _topup_context(MARKETING_IMAGE_BUDGET - 1)
    context["candidates"].update({
        "infographic_hero": {"plan": SimpleNamespace(details=3)},
        "headline_hero": {"plan": SimpleNamespace(details=0)},
    })
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)

    def candidate(ctx, template, *, studio_hero=b""):
        if template == "infographic_hero":
            assert ctx["image_budget"].try_reserve()
            ctx["winners"][template] = (b"verified-photo", "focus-url")
            return "focus-url"
        assert template == "headline_hero"
        assert ctx["image_budget"].remaining == 0
        assert studio_hero == b"verified-photo"
        return "headline-url"

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    carousel = ["old-url"]
    completion = {"completed": ["infographic_details"]}
    service._finish_marketing_candidates(context, carousel, completion)

    assert carousel == ["focus-url", "old-url", "headline-url"]
    assert completion["completed"] == ["infographic_details", "infographic_hero", "headline_hero"]


def test_single_topup_repairs_layout_then_white_person_then_two_approved_details(monkeypatch):
    service = _service()
    context = _topup_context(10)
    context["candidates"] = {
        "headline_hero": {"plan": SimpleNamespace(details=0)},
    }
    context["winners"] = {}
    context["detail_image_paths"] = ["qc-failed"]
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    monkeypatch.setattr(service, "_approved_detail_paths", lambda paths, _workspace: [
        value for value in paths if value != "qc-failed"
    ])
    calls = []

    def candidate(ctx, template):
        assert ctx["image_budget"].try_reserve()
        calls.append("layout")
        ctx["winners"][template] = (b"hero", template + "-url")
        return template + "-url"

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    completion = {"auto_detail_approved_count": 0}

    def white():
        calls.append("white")
        return True

    def person():
        calls.append("person")
        return True

    def detail():
        calls.append("detail")
        completion["auto_detail_approved_count"] += 1
        return True

    service._finish_marketing_candidates(
        context, [], completion,
        {"auto-detail": detail, "auto-person": person, "white-main": white},
    )

    assert calls[:5] == ["layout", "white", "person", "detail", "detail"]
    assert completion["auto_detail_approved_count"] == 2


def test_single_topup_skips_detail_repairs_when_required_carousel_layout_is_missing(monkeypatch):
    service = _service()
    context = _topup_context(18)
    context["candidates"] = {
        "headline_hero": {"plan": SimpleNamespace(details=0)},
        "infographic_hero": {"plan": SimpleNamespace(details=3)},
    }
    context["winners"] = {"headline_hero": (b"hero", "headline-url")}
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def candidate(ctx, template):
        assert ctx["image_budget"].try_reserve()
        calls.append("carousel:" + template)
        return ""  # Keep the required infographic missing.

    def detail():
        calls.append("detail")
        return True

    def person():
        calls.append("person")
        return True

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    completion = {
        "requested": ["headline_hero", "infographic_hero"],
        "completed": ["headline_hero"],
        "auto_detail_approved_count": 0,
    }
    service._finish_marketing_candidates(
        context, ["headline-url"], completion,
        {"auto-detail": detail, "auto-person": person},
    )

    assert calls == ["carousel:infographic_hero"]
    assert completion["auto_detail_deferred"] is True
    assert "marketing:topup:skip-detail:carousel-incomplete:infographic_hero" in context["ai_notes"]


def test_single_topup_bounds_detail_attempts_after_carousel_is_complete(monkeypatch):
    service = _service()
    context = _topup_context(14)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    budget = context["image_budget"]
    calls = []

    def reject_detail():
        calls.append("detail")
        assert budget.try_reserve()
        assert budget.try_reserve()
        return False

    completion = {"requested": ["infographic_details"], "completed": ["infographic_details"]}
    service._finish_marketing_candidates(
        context, ["old-url"], completion, {"auto-detail": reject_detail},
    )
    assert calls == ["detail", "detail"]
    assert budget.used == 18
    assert budget.remaining == 2


def test_single_topup_empty_or_exception_refunds_and_stops(monkeypatch):
    service = _service()
    context = _topup_context()
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def candidate(ctx, _):
        budget = ctx["image_budget"]
        assert budget.try_reserve()
        budget.release()
        calls.append(1)
        if len(calls) % 2:
            raise RuntimeError("offline failure")
        return ""

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    carousel = ["old-url"]
    service._finish_marketing_candidates(context, carousel, {})
    assert len(calls) == 3
    assert context["image_budget"].used == 12
    assert carousel == ["old-url"]
    assert "empty-limit" in context["ai_notes"][-1]


def test_single_topup_set_mode_and_cancel_do_not_generate(monkeypatch):
    import pytest

    service = _service()
    context = _topup_context()
    context["enabled"] = False
    monkeypatch.setattr(service, "_marketing_candidate_attempt", lambda *_: (_ for _ in ()).throw(AssertionError()))
    service._finish_marketing_candidates(context, ["old-url"], {})
    context["enabled"] = True
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: (_ for _ in ()).throw(service_module._TaskControlStopped("cancelled")))
    with pytest.raises(service_module._TaskControlStopped):
        service._finish_marketing_candidates(context, ["old-url"], {})


def test_topup_is_after_detail_person_and_before_manifest():
    import inspect

    source = inspect.getsource(ProductProcessingService._process_one)
    assert source.index('repairs["auto-person"]') < source.index("self._finish_marketing_candidates(")
    sku_insert = source.index("[original_main_path, *grid_image_paths, alternate_path]")
    assert source.index("self._finish_marketing_candidates(") < sku_insert
    assert sku_insert < source.index("image_manifest: list")
