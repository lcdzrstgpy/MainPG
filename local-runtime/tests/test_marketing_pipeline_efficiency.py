"""P1 效率优化回归：品类规则短路/缓存、Pro 熔断判定与任务级切换。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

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


def _jpeg(width: int, height: int) -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.new("RGB", (width, height), (200, 190, 180))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def test_marketing_hero_aspect_ok_rejects_square_only_for_landscape() -> None:
    check = ProductProcessingService._marketing_hero_aspect_ok
    assert check(_jpeg(2048, 1024), "2048x1024") is True
    assert check(_jpeg(1774, 887), "2048x1024") is True
    assert check(_jpeg(1275, 1233), "2048x1024") is False
    # 方图版式（scene/studio）或其它尺寸不拦
    assert check(_jpeg(1275, 1233), "2048x2048") is True
    assert check(_jpeg(1275, 1233), "") is True
    assert check(b"", "2048x1024") is True


def test_candidate_attempt_landscape_size_and_square_rejection(monkeypatch) -> None:
    from dataclasses import replace
    from io import BytesIO

    from PIL import Image

    from wh_local.modules.product_processing.domain import marketing_pipeline
    from wh_local.modules.product_processing.domain.marketing_pipeline import plan_for
    from wh_local.modules.product_processing.domain.premium_prompts import fallback_copy

    service = _service()
    captured: list[dict] = []

    def fake_make_render(_hint, **kwargs):
        captured.append(kwargs)
        return lambda *_a, **_k: pytest.fail("studio hero 分支不应触发生图")

    notes: list[str] = []
    recipe = {
        "plan": replace(plan_for("infographic_hero"), candidates=1),
        "copy": fallback_copy("infographic_hero"),
        "refs": [],
        "skeleton": "S1",
        "pose": "",
        "structure_hint": "",
        "usage_action": "",
        "judge_refs": [],
    }
    context = {
        "enabled": True,
        "candidates": {"infographic_hero": recipe},
        "detail_images": [(b"d1", "Blade"), (b"d2", "Handle"), (b"d3", "Pivot")],
        "ai_notes": notes,
        "judge_refs": [],
        "tier": "highest",
        "make_render": fake_make_render,
        "image_budget": None,
        "category_id": "hand_tools",
        "category_seed": 2,
        "subject": "Scissors",
        "instructions": "",
        "style_template": "auto",
        "hero_image_size": "2048x1024",
        "task_id": 1,
        "draft_id": 1,
        "workspace_id": "local",
        "refs": [],
        "winners": {},
        "visual_design": None,
    }

    # 1) 补量返回方图：必须弃用，不能覆盖已有横版成图
    square = _jpeg(1275, 1233)
    assert service._marketing_candidate_attempt(context, "infographic_hero", studio_hero=square) == ""
    assert captured[0]["image_size"] == "2048x1024"
    assert "marketing:infographic_hero:topup:aspect-rejected" in notes

    # 2) 补量返回 2:1 横图：接受并写入 winners
    wide = _jpeg(1774, 887)
    monkeypatch.setattr(marketing_pipeline, "compose", lambda **_kwargs: b"composed-wide")
    monkeypatch.setattr(
        service, "_persist_media_for_preview", lambda *_args, **_kwargs: ["preview://wide"]
    )
    url = service._marketing_candidate_attempt(context, "infographic_hero", studio_hero=wide)
    assert url == "preview://wide"
    assert context["winners"]["infographic_hero"][0] == wide
    assert captured[1]["image_size"] == "2048x1024"


def test_marketing_render_forwards_landscape_image_size() -> None:
    service = _service()
    seen_sizes: list[str] = []

    class FakeProcessor:
        def generate(self, **kwargs):
            seen_sizes.append(str(kwargs.get("image_size") or ""))
            return SimpleNamespace(content=b"image", model=kwargs.get("model_override"))

    service._marketing_render(
        FakeProcessor(), "prompt", ["ref"], [], {"enabled": True},
        tier="standard", image_size="2048x1024",
    )
    assert seen_sizes == ["2048x1024"]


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


def test_marketing_render_exhausted_scope_never_falls_back_or_uses_other_protection():
    import pytest

    from wh_local.modules.product_processing.domain.image_budget import ImageBudget, ImageBudgetExhausted

    budget = ImageBudget(2)
    budget.protect("auto-detail", 2)
    calls = []
    processor = SimpleNamespace(generate=lambda **kwargs: calls.append(kwargs))
    state = {"enabled": True, "image_budget": budget.scope("hero")}

    with pytest.raises(ImageBudgetExhausted):
        _service()._marketing_render(processor, "prompt", ["ref"], [], state)

    assert calls == []
    assert state["enabled"] is True
    assert budget.used == 0
    assert budget.scope("auto-detail").remaining == 2


def test_marketing_render_model_fallback_refunds_only_its_own_scope(monkeypatch):
    from wh_local.modules.product_processing import provider_config
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    monkeypatch.setattr(provider_config, "marketing_image_models", lambda: ("pro", "flash"))
    budget = ImageBudget(4)
    budget.protect("hero", 2)
    budget.protect("auto-detail", 2)
    scope = budget.scope("hero")
    calls = []

    def generate(**kwargs):
        calls.append(kwargs["model_override"])
        assert budget.used == 1
        assert budget.remaining == 0
        assert budget.scope("auto-detail").remaining == 2
        if kwargs["model_override"] == "pro":
            raise RuntimeError("model not granted")
        return SimpleNamespace(content=b"photo")

    state = {"enabled": True, "image_budget": scope}
    result = _service()._marketing_render(SimpleNamespace(generate=generate), "prompt", ["ref"], [], state)

    assert result.content == b"photo"
    assert calls == ["pro", "flash"]
    assert budget.used == scope.used == 1
    assert scope.remaining == 1
    assert budget.scope("auto-detail").remaining == 2
    assert state["enabled"] is False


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


def test_single_topup_runs_protected_detail_repairs_after_free_budget_is_spent(monkeypatch):
    service = _service()
    context = _topup_context(16)
    budget = context["image_budget"]
    budget.protect("auto-detail", 2)
    budget.protect("auto-person", 2)
    while budget.try_reserve():
        pass
    assert budget.used == 16
    assert budget.remaining == 0
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def repair(label):
        def run():
            calls.append(label)
            assert budget.scope(label).try_reserve()
            assert budget.scope(label).try_reserve()
            return True
        return run

    service._finish_marketing_candidates(
        context, [], {},
        {"auto-detail": repair("auto-detail"), "auto-person": repair("auto-person")},
    )
    assert calls == ["auto-person", "auto-detail"]
    assert budget.used == 20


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


def test_single_topup_repairs_layout_then_white_person_then_one_approved_detail(monkeypatch):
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

    assert calls[:4] == ["layout", "white", "person", "detail"]
    assert calls.count("detail") == 1
    assert calls.count("person") == 1
    assert completion["auto_detail_approved_count"] == 1


def test_single_topup_repairs_details_even_when_required_carousel_layout_is_missing(monkeypatch):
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
        assert context["image_budget"].scope("auto-detail").try_reserve()
        completion["auto_detail"] = True
        return True

    def person():
        calls.append("person")
        completion["auto_person"] = True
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

    assert calls == ["carousel:infographic_hero", "person", "detail"]
    assert "marketing:topup:carousel-incomplete:infographic_hero" in context["ai_notes"]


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
    assert calls == ["detail"]
    assert budget.used == 16
    assert budget.remaining == 4


def test_single_topup_retries_failed_detail_at_target_before_optional_layout(monkeypatch):
    service = _service()
    context = _topup_context(14)
    budget = context["image_budget"]
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []
    completion = {
        "requested": ["infographic_details"], "completed": ["infographic_details"],
        "auto_detail": False, "auto_person": True,
    }

    def detail():
        calls.append("detail")
        assert budget.scope("auto-detail").try_reserve()
        completion["auto_detail"] = len(calls) == 2
        return completion["auto_detail"]

    monkeypatch.setattr(service, "_marketing_candidate_attempt", lambda *_: calls.append("layout"))
    service._finish_marketing_candidates(
        context, ["old-url"], completion, {"auto-detail": detail},
    )
    assert calls == ["detail", "detail"]
    assert completion["auto_detail"] is True
    assert budget.used == 16


def test_single_topup_retries_missing_hero_at_eighteen_before_optional_layout(monkeypatch):
    service = _service()
    context = _topup_context(18)
    context["candidates"]["infographic_hero"] = {"plan": SimpleNamespace(details=0)}
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def candidate(ctx, template):
        assert template == "infographic_hero"
        assert ctx["image_budget"].try_reserve()
        calls.append(template)
        return "hero-url" if len(calls) == 2 else ""

    monkeypatch.setattr(service, "_marketing_candidate_attempt", candidate)
    completion = {
        "requested": ["infographic_details", "infographic_hero"],
        "completed": ["infographic_details"],
    }
    carousel = ["old-url"]
    service._finish_marketing_candidates(context, carousel, completion)
    assert calls == ["infographic_hero", "infographic_hero"]
    assert context["image_budget"].used == 20
    assert carousel == ["hero-url", "old-url"]
    assert completion["completed"] == ["infographic_details", "infographic_hero"]


def test_single_topup_limits_mandatory_requests_to_eighteen(monkeypatch):
    service = _service()
    context = _topup_context(0)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def repair():
        calls.append("repair")
        assert context["image_budget"].try_reserve()
        return True

    service._finish_marketing_candidates(
        context, ["old-url"], {}, {f"required-{index}": repair for index in range(20)},
    )
    assert len(calls) == 18
    assert context["image_budget"].used == 18
    assert "request-limit" in context["ai_notes"][-1]


def test_single_topup_failed_mandatory_detail_blocks_optional_topup(monkeypatch):
    service = _service()
    context = _topup_context(10)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    calls = []

    def detail():
        calls.append("detail")
        assert context["image_budget"].scope("auto-detail").try_reserve()
        return False

    monkeypatch.setattr(service, "_marketing_candidate_attempt", lambda *_: calls.append("layout"))
    service._finish_marketing_candidates(
        context, ["old-url"], {"auto_detail": False}, {"auto-detail": detail},
    )
    assert calls == ["detail", "detail"]
    assert context["image_budget"].used == 12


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


def test_detail_repair_retains_rejections_and_isolates_person_paths():
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(ProductProcessingService._process_one))
    node = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "repair_detail"
    )
    repair_source = ast.get_source_segment(source, node)
    wrapper = "def bind():\n    detail_images_via_ai = False\n"
    wrapper += textwrap.indent(repair_source, "    ")
    wrapper += "\n    return repair_detail\n"
    service = _service()
    outputs = {
        "detail": (["failed-detail", "clear-detail"], True),
        "person": (["failed-person", "clear-person"], True),
    }
    service._generate_detail_photo = lambda *_args, **_kwargs: outputs["detail"]
    service._generate_person_usage_photo = lambda *_args, **_kwargs: outputs["person"]
    service._approved_detail_paths = lambda paths, _workspace: [
        value for value in paths if value.startswith("clear")
    ]
    paths = ["prior-detail"]
    carousel = []
    completion = {}
    namespace = dict(
        self=service, local_title="", title="Product", category="", raw={},
        vision_identity={}, ai_notes=[], workspace_id="local", batch_image_prompt="",
        draft={"id": 1}, task_id=1, description="", locked_marketing_refs=["main"],
        detail_image_paths=paths, grid_image_paths=carousel, marketing_completion=completion,
        Any=object,
    )
    exec(wrapper, namespace)
    repair = namespace["bind"]()
    assert repair(True)
    assert completion == {"auto_person": True}
    assert carousel == []
    assert repair()
    assert paths == ["prior-detail", "failed-person", "clear-person", "failed-detail", "clear-detail"]
    assert carousel == ["clear-detail"]
    assert completion["auto_detail_approved_count"] == 1
    assert completion["auto_detail"] is True
    outputs["detail"] = (["manual-detail"], False)
    assert not repair()
    assert paths[-1] == "manual-detail"
    assert completion["auto_detail_approved_count"] == 0
    assert completion["auto_detail"] is False
    assert carousel == ["clear-detail"]


def test_set_scene_and_family_keep_filtered_bullets(monkeypatch):
    from wh_local.modules.product_processing.domain import infographic_composer, marketing_pipeline
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    received = []
    def render(**kwargs):
        received.append(kwargs["copy"].bullets)
        return b"composed"

    monkeypatch.setattr(infographic_composer, "render_set_scene", render)
    monkeypatch.setattr(infographic_composer, "render_set_family", render)
    for template in ("set_scene", "set_family"):
        assert marketing_pipeline.compose(
            plan=marketing_pipeline.plan_for(template),
            copy=MarketingCopy("Set", bullets=["Small Scissors", "best Large Scissors"]),
            blocks={"hero": b"photo", "set_count": 3},
        ) == b"composed"
    assert received == [["Small Scissors", "Large Scissors"]] * 2


def test_same_name_set_pieces_keep_distinct_source_crops():
    from io import BytesIO
    from PIL import Image

    image = Image.new("RGB", (1000, 1000), "red")
    image.paste("blue", (500, 0, 1000, 1000))
    source = BytesIO()
    image.save(source, format="PNG")
    pieces = []
    _service()._fill_set_pieces(
        source.getvalue(),
        [{"name": "Scissors", "x": 250, "y": 500}, {"name": "Scissors", "x": 750, "y": 500}],
        pieces, source_size=(1000, 1000), crop_box=(0, 0, 1000, 1000),
        scale=1, paste_at=(0, 0), side=1000,
    )
    assert len(pieces) == 2
    assert pieces[0]["crop"] != pieces[1]["crop"]
    for piece, channel in zip(pieces, (0, 2)):
        with Image.open(BytesIO(piece["crop"])) as cropped:
            assert cropped.getpixel((cropped.width // 2, cropped.height // 2))[channel] > 240


def test_set_scene_uses_classified_chinese_cleanup(monkeypatch):
    service = _service()
    cleaned = []
    monkeypatch.setattr(service, "_marketing_render", lambda *args, **kwargs: SimpleNamespace(content=b"candidate"))
    monkeypatch.setattr(service, "_marketing_dechinese", lambda content, **kwargs: cleaned.append(kwargs["label"]) or b"preserved-product-print")
    monkeypatch.setattr(service, "_marketing_scene_ok", lambda content, *args: content == b"preserved-product-print")
    monkeypatch.setattr(service, "_marketing_tighten_hero", lambda content: content)
    monkeypatch.setattr(service, "_marketing_vision_data_url", lambda content: "data:image/png;base64,eA==")
    from wh_local.modules.product_processing.domain import marketing_gen

    monkeypatch.setattr(marketing_gen, "judge_order", lambda *args, **kwargs: [0, 1])
    result = service._marketing_set_scene_hero(
        object(), b"reference", [], set_count=3, judge=object(), judge_refs=[],
        ai_notes=[], pro_state={},
    )
    assert result == b"preserved-product-print"
    assert cleaned == ["set-scene", "set-scene"]


def test_topup_is_after_detail_person_and_before_manifest():
    import inspect

    source = inspect.getsource(ProductProcessingService._process_one)
    assert source.index('repairs["auto-person"]') < source.index("self._finish_marketing_candidates(")
    assert source.index("self._finish_marketing_candidates(") < source.index("image_manifest: list")
    assert "sku_showcase_paths" not in source
    assert "sku_showcase_out" not in source
    assert "grid_image_paths = list(dict.fromkeys([original_main_path" not in source
    marketing = inspect.getsource(ProductProcessingService._generate_marketing_images)
    assert 'stage="marketing_sku_showcase"' in marketing
    assert "library_only=True" in marketing
    assert "marketing_sku_original_main" not in marketing


@pytest.fixture
def offline_marketing_network(monkeypatch):
    import socket

    def no_network(*_args, **_kwargs):
        pytest.fail("营销修复测试禁止网络访问")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)


def _bind_marketing_repair(method, namespace, *, main_path):
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(method))
    tree = ast.parse(source)
    repair = next(node for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef) and node.name == "repair_composed")
    validation = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.Call)
                      and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "_marketing_validate_composed"
                      and any(kw.arg == "targeted_repair" for kw in node.keywords))
    recompose = next(kw.value for kw in validation.keywords if kw.arg == "recompose")
    omit = next(kw.value for kw in validation.keywords if kw.arg == "recompose_without_detail")
    callout_name = "callout_parts" if main_path else "callouts"
    wrapper = f"def bind():\n    original_hero = initial_hero\n    {callout_name} = initial_callouts\n"
    if main_path:
        # 主流程把修复闭包放进 _queue_template，用 state 承载可变结果。
        wrapper += (
            "    state = {'original_hero': original_hero, 'callout_parts': callout_parts,"
            " 'details': details, 'blocks': blocks}\n"
            "    _template = template\n"
            "    _plan = plan\n"
            "    _copy = copy\n"
            "    _template_refs = template_refs\n"
            "    _judge_refs = template_judge_refs\n"
            "    _skeleton = skeleton\n"
            "    _structure_hint = structure_hint\n"
            "    _people_ok = people_ok\n"
            "    _usage_action = usage_action\n"
            "    _use_alternate_color = use_alternate_color\n"
            "    _instruction_text = instruction_text\n"
            "    _pose = pose\n"
            "    _set_count = set_count\n"
        )
    else:
        nested_recompose = next(node for node in ast.walk(tree)
                                if isinstance(node, ast.FunctionDef) and node.name == "recompose")
        wrapper += textwrap.indent(ast.get_source_segment(source, nested_recompose), "    ") + "\n"
    wrapper += textwrap.indent(ast.get_source_segment(source, repair), "    ") + "\n"
    if main_path:
        wrapper += (
            f"    return repair_composed, {ast.unparse(recompose)}, {ast.unparse(omit)},"
            " lambda: (state['original_hero'], state['callout_parts'])\n"
        )
    else:
        wrapper += f"    return repair_composed, {ast.unparse(recompose)}, {ast.unparse(omit)}, lambda: (original_hero, {callout_name})\n"
    exec(wrapper, namespace)
    return namespace["bind"]()


@pytest.mark.parametrize("main_path", [True, False], ids=["main", "topup"])
@pytest.mark.parametrize("spec_kind,qc_pass,budget_slots", [
    ("missing", True, 1),
    ("label-only", True, 1),
    ("valid", True, 1),
    ("valid", False, 1),
    ("valid", True, 0),
])
def test_feature_repair_rebuilds_true_crop_coordinates_and_rechecks(
    monkeypatch, offline_marketing_network, main_path, spec_kind, qc_pass, budget_slots,
):
    from dataclasses import replace
    from io import BytesIO

    from PIL import Image

    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.detail_specs import specs_from_callout_parts
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    def image(color):
        buffer = BytesIO()
        Image.new("RGB", (300, 300), color).save(buffer, format="PNG")
        return buffer.getvalue()

    old, new = image((220, 80, 80)), image((70, 220, 100))
    plan = replace(pipeline.plan_for("feature_cards"), details=1, candidates=1)
    copy = MarketingCopy("Product", bullets=["Verified part"])
    old_parts = [{"label": "Old part", "x": 250, "y": 250}]
    new_parts = [{"label": "New part", "x": 750, "y": 750}]
    specs_seen, renders, posters, qc_seen = [], [], [], []
    budget = ImageBudget(1)
    if not budget_slots:
        assert budget.try_reserve()
    # Isolate segmentation/model discovery, not crop extraction or coordinate checks.
    monkeypatch.setattr(pipeline, "_product_bbox_ratios", lambda _: None)

    def forbidden_render(*_args, **_kwargs):
        pytest.fail("真实裁片不应触发额外生图")

    def html_renderer(hero, details, _copy, _category, callouts, **_kwargs):
        expected = old_parts if hero == old else new_parts
        assert callouts[0]["x"] == expected[0]["x"]
        assert callouts[0]["y"] == expected[0]["y"]
        assert callouts[0]["label"] == details[0][1] == expected[0]["label"]
        with Image.open(BytesIO(details[0][0])) as cropped:
            red, green, _ = cropped.getpixel((cropped.width // 2, cropped.height // 2))
            assert (red > green) == (hero == old)
        posters.append((hero, details, callouts))
        return b"old-poster" if hero == old else b"new-poster"

    monkeypatch.setattr(pipeline, "_compose_feature_cards_html", html_renderer)
    blocks = pipeline.render_blocks(
        plan=plan, copy=copy, refs=["offline-ref"], render=forbidden_render,
        hero_override=old, skip_hero=True,
        specs_factory=lambda _: specs_from_callout_parts(old_parts),
    )
    blocks.update(set_count=1, visual_design={"palette": "kept"}, background_bytes=b"background")
    initial = pipeline.compose(plan=plan, copy=copy, blocks=blocks)
    initial_callouts = list(blocks["callout_parts"])
    details = list(blocks["details"])

    def specs_for(hero, limit, *, callout=False):
        assert hero == new and limit == 1 and callout is True
        specs_seen.append(hero)
        parts = new_parts if spec_kind == "valid" else ([{"label": "New part"}] if spec_kind == "label-only" else [])
        return specs_from_callout_parts(parts, limit=limit)

    def make_render(*_args, **kwargs):
        assert kwargs["budget_key"] == "qc-repair"
        assert kwargs["retry_allowed"] is False

        def render(_prompt, _refs, count):
            assert count == 1
            assert budget.scope("qc-repair").try_reserve()
            renders.append(new)
            return new
        return render

    service = _service()
    def qc(content, *_args, **_kwargs):
        qc_seen.append(content)
        if content == b"old-poster":
            return False, ["wrong product shape"]
        return qc_pass, [] if qc_pass else ["wrong product shape"]

    monkeypatch.setattr(service, "_marketing_qc_composed", qc)
    notes = []
    recipe = dict(copy=copy, refs=["offline-ref"], structure_hint="", pose="")
    context = dict(
        image_budget=budget, make_render=make_render, category_id="", category_seed=0,
        subject="Product", instructions="", style_template="auto", tier="standard",
        detail_specs_for=specs_for,
    )
    namespace = dict(
        self=service, initial_hero=old, initial_callouts=initial_callouts, blocks=blocks,
        details=details, image_budget=budget, ai_notes=notes, notes=notes,
        _qc_correction_prompt=service_module._qc_correction_prompt,
        _make_render=make_render, structure_hint="", template_refs=["offline-ref"],
        template_judge_refs=["offline-ref"], judge_refs=["offline-ref"],
        use_alternate_color=False, skeleton="S2", set_count=1, people_ok=True,
        usage_action="offline", template="feature_cards", image_tier="standard",
        render_hero_block=pipeline.render_hero_block, render_blocks=pipeline.render_blocks,
        compose_plan=pipeline.compose, compose=pipeline.compose, replace=replace,
        plan=plan, copy=copy, category_id="", category_seed=0, vision_subject="Product",
        instruction_text="", pose="", style_template="auto", studio_hero=b"",
        _marketing_lift_hero=lambda hero: hero, background_overlay=lambda hero: hero,
        _detail_specs_for=specs_for, context=context, recipe=recipe,
    )
    method = (ProductProcessingService._generate_marketing_images if main_path
              else ProductProcessingService._marketing_candidate_attempt)
    repair, recompose, omit, state = _bind_marketing_repair(method, namespace, main_path=main_path)
    result = service._marketing_validate_composed(
        initial, ["offline-ref"], "feature_cards", "S2", recompose=recompose,
        alternatives=[], targeted_repair=repair, ai_notes=notes,
    )
    rebuilt = spec_kind == "valid" and bool(budget_slots)
    assert result == (b"new-poster" if rebuilt and qc_pass else b"")
    assert qc_seen == ([b"old-poster", b"new-poster"] if rebuilt else [b"old-poster"])
    assert renders == ([new] if budget_slots else [])
    assert specs_seen == ([new] if budget_slots else [])
    assert budget.used == budget.total == 1
    if rebuilt:
        assert state()[0] == new
        assert state()[1] == blocks["callout_parts"]
        assert details == blocks["details"]
        assert blocks["visual_design"] == {"palette": "kept"}
        assert blocks["background_bytes"] == b"background"
        # Recompose must also use new details/markers, never the old closure values.
        assert recompose("S1", True) == b"new-poster"
        assert omit(0) is None
        assert len(posters) == 3
    else:
        assert state() == (old, initial_callouts)
        assert blocks["hero"] == old
        assert len(posters) == 1


@pytest.mark.parametrize("new_coords,final_qc", [(False, True), (True, False), (True, True)])
def test_topup_feature_repair_persists_only_relocated_qc_passed_image(
    monkeypatch, offline_marketing_network, new_coords, final_qc,
):
    from dataclasses import replace
    from io import BytesIO

    from PIL import Image

    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.detail_specs import specs_from_callout_parts
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    photos = []
    for color in ((220, 80, 80), (70, 220, 100)):
        buffer = BytesIO()
        Image.new("RGB", (300, 300), color).save(buffer, format="PNG")
        photos.append(buffer.getvalue())
    old, new = photos
    service, budget = _service(), ImageBudget(1)
    seen_specs, checked, persisted = [], [], []
    monkeypatch.setattr(pipeline, "_product_bbox_ratios", lambda _: None)
    monkeypatch.setattr(pipeline, "_compose_feature_cards_html",
                        lambda hero, *_args, **_kwargs: b"old" if hero == old else b"repaired")

    def specs(hero, limit, *, callout):
        assert callout is True
        seen_specs.append(hero)
        parts = [{"label": "Old" if hero == old else "New", "x": 250 if hero == old else 750, "y": 500}]
        return specs_from_callout_parts(parts if hero == old or new_coords else [], limit=limit)

    def make_render(*_args, **kwargs):
        def render(_prompt, _refs, count):
            assert kwargs["budget_key"] == "qc-repair"
            assert count == 1 and budget.scope("qc-repair").try_reserve()
            return new
        return render

    def qc(image, *_args, **_kwargs):
        checked.append(image)
        return (True, []) if image == b"repaired" and final_qc else (False, ["wrong product shape"])

    def persist(media, *_args):
        persisted.extend(media)
        return ["preview://repaired"]

    monkeypatch.setattr(service, "_marketing_qc_composed", qc)
    monkeypatch.setattr(service, "_persist_media_for_preview", persist)
    context = dict(
        candidates={"feature_cards": dict(
            plan=replace(pipeline.plan_for("feature_cards"), details=1, candidates=1),
            skeleton="S2", usage_action="offline", copy=MarketingCopy("Product"),
            refs=["offline-ref"], structure_hint="", pose="",
        )},
        ai_notes=[], judge_refs=["offline-ref"], refs=["offline-ref"],
        make_render=make_render, tier="standard", category_id="", category_seed=0,
        subject="Product", instructions="", style_template="auto", winners={},
        image_budget=budget, detail_images=[], detail_specs_for=specs,
        reference_bytes=old, pro_state={}, task_id=1, draft_id=2, workspace_id="local",
    )
    result = service._marketing_candidate_attempt(context, "feature_cards", studio_hero=old)
    approved = new_coords and final_qc
    assert result == ("preview://repaired" if approved else "")
    assert seen_specs == [old, new]
    assert checked == ([b"old", b"repaired"] if new_coords else [b"old"])
    assert [part.content for part in persisted] == ([b"repaired"] if approved else [])
    assert context["winners"] == ({"feature_cards": (new, result)} if approved else {})
    assert budget.used == budget.total == 1


@pytest.mark.parametrize("issues,accept_retry,expected_layout", [
    (["product cropped"], False, "S2"),
    (["layout overlap"], False, "S1"),
    (["wrong product shape"], False, None),
    (["product cropped"], True, "S2"),
    (["layout overlap"], True, "S1"),
])
def test_set_single_template_fallback_rechecks_before_save(
    monkeypatch, offline_marketing_network, issues, accept_retry, expected_layout,
):
    import ast
    import inspect
    import textwrap

    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    # Execute the real API fallback branch without model, draft/database or asset setup.
    source = textwrap.dedent(inspect.getsource(ProductProcessingService.generate_marketing_image_api))
    branch = next(node for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "composed and judge_refs and (template not in _SET_TEMPLATES)")
    branch_source = "\n".join(ast.get_source_segment(source, node) for node in branch.body)
    service = _service()
    qc_seen, layouts = [], []
    def qc(content, _refs, _template, layout, *_args, **_kwargs):
        qc_seen.append((content, layout))
        return (True, []) if len(qc_seen) > 1 and accept_retry else (False, issues)

    def html_renderer(**kwargs):
        layouts.append((kwargs["skeleton"], kwargs["contain"]))
        return b"recomposed-poster"

    monkeypatch.setattr(service, "_marketing_qc_composed", qc)
    monkeypatch.setattr(pipeline, "_compose_skeleton_html", html_renderer)
    namespace = dict(
        self=service, composed=b"original-poster", judge_refs=["offline-ref"],
        template="side_rail", skeleton="S2", ai_notes=[], set_count=3,
        people_ok=False, plan=pipeline.plan_for("side_rail"),
        copy=MarketingCopy("Set"), blocks={"hero": b"set-photo", "set_count": 3},
        callout_parts=None, compose_plan=pipeline.compose,
    )
    exec(branch_source, namespace)
    assert namespace["composed"] == (b"recomposed-poster" if accept_retry else b"")
    assert qc_seen[0] == (b"original-poster", "S2")
    if expected_layout:
        assert layouts == [(expected_layout, "cropped" in issues[0])]
        assert qc_seen[1] == (b"recomposed-poster", expected_layout)
    else:
        assert layouts == []
        assert len(qc_seen) == 1
