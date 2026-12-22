from types import SimpleNamespace

from wh_local.modules.product_processing import service as service_module
from wh_local.modules.product_processing.service import ProductProcessingService
from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline
from wh_local.modules.product_processing.infrastructure import media as media_module


def test_topup_candidate_retries_with_vision_correction(monkeypatch):
    service = object.__new__(ProductProcessingService)
    prompts = []
    verified = []

    class Budget:
        remaining = 3

    def make_render(_hint, *, verify, **_kwargs):
        def render(prompt, _refs, _count=1):
            prompts.append(prompt)
            if len(prompts) == 1:
                verify(b"rejected")
                return b""
            assert verify(b"accepted")
            return b"accepted"
        return render

    def is_clean(candidate, _refs, _skeleton, notes, **kwargs):
        if candidate == b"rejected":
            kwargs["issue_sink"].append("The scissors blades are fused together")
            return False
        verified.append(candidate)
        return True

    monkeypatch.setattr(service, "_marketing_candidate_is_clean", is_clean)
    monkeypatch.setattr(service_module, "_marketing_lift_hero", lambda content: content)
    monkeypatch.setattr(
        pipeline,
        "render_hero_block",
        lambda plan, *, render, **_kwargs: render("BASE PROMPT", ["ref"], 1),
    )
    monkeypatch.setattr(pipeline, "render_blocks", lambda **_kwargs: {"details": []})
    monkeypatch.setattr(pipeline, "compose", lambda **_kwargs: b"composed")
    monkeypatch.setattr(service, "_marketing_validate_composed", lambda composed, *_args, **_kwargs: composed)
    monkeypatch.setattr(service, "_persist_media_for_preview", lambda *_args: ["saved-url"])
    monkeypatch.setattr(media_module, "GeneratedMedia", lambda **kwargs: kwargs)
    context = {
        "candidates": {
            "headline_hero": {
                "plan": SimpleNamespace(candidates=1, details=0), "skeleton": "S1",
                "usage_action": "", "structure_hint": "structure",
                "copy": None, "refs": ["ref"], "pose": "",
            }
        },
        "ai_notes": [], "judge_refs": ["judge-ref"], "tier": "highest",
        "category_id": "hand_tools", "category_seed": 1, "subject": "scissors",
        "instructions": "", "style_template": "auto", "image_budget": Budget(),
        "refs": ["ref"], "task_id": 1, "draft_id": 1, "workspace_id": "local",
        "winners": {}, "detail_images": [], "reference_bytes": b"ref",
        "detail_specs_for": lambda *_args, **_kwargs: [], "pro_state": {},
        "make_render": make_render,
    }

    result = service._marketing_candidate_attempt(context, "headline_hero")

    assert result == "saved-url"
    assert len(prompts) == 2
    assert "The two blades" not in prompts[0]
    assert "fused together" in prompts[1]
    assert verified == [b"accepted"]
    assert "marketing:headline_hero:topup:vision-correction" in context["ai_notes"]
