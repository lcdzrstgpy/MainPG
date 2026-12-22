from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from wh_local.modules.product_processing.domain import marketing_gen, marketing_pipeline
from wh_local.modules.product_processing.domain.image_budget import ImageBudget
from wh_local.modules.product_processing.service import ProductProcessingService


class _RenderFinished(BaseException):
    pass


@pytest.fixture
def render_harness(monkeypatch):
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.domain import image_budget

    service = object.__new__(ProductProcessingService)
    service.repository = SimpleNamespace(list_source_images=lambda **_: [])
    monkeypatch.setattr(service, "_marketing_media_processor", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(service, "_marketing_pick_references", lambda *_, **__: ["offline-ref"])
    monkeypatch.setattr(service, "_marketing_reference_bytes", lambda *_: b"reference")
    monkeypatch.setattr(service, "_marketing_category_id", lambda **_: "home_kitchen")
    monkeypatch.setattr(service, "_marketing_visual_design", lambda **_: {})
    monkeypatch.setattr(service, "_ensure_marketing_layout_plan", lambda *_, **__: {})
    monkeypatch.setattr(service, "_marketing_copy_set", lambda *_, **__: {"side_rail": None})
    monkeypatch.setattr(service, "_marketing_judge_reference_urls", lambda *_: ["offline-ref"])
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *_: None)
    monkeypatch.setattr(service, "_detail_photo_type", lambda _: ("image/png", ".png"))
    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", lambda **_: SimpleNamespace(
        complete=lambda *_, **__: pytest.fail("must not call a model")))
    monkeypatch.setattr(marketing_gen, "judge_order", lambda candidates, **_: list(range(len(candidates))))

    def run(photos, *, failures=(), gate_failures=(), count=1, save_fails=(),
            gate_raises=(), expected_error=None, verify_raises=(), target="hero",
            budget_total=20):
        notes, saved, render_calls, verify_calls, gate_calls, attempts = [], [], [], [], [], []
        lock = threading.Lock()
        pending = iter(photos)
        budget = ImageBudget(budget_total)
        monkeypatch.setattr(image_budget, "budget_for", lambda *_: budget)

        def render(_processor, prompt, refs, _notes, state, *, tier):
            with lock:
                assert state["image_budget"].try_reserve()
                content = next(pending)
                render_calls.append((content, prompt, tier))
            return SimpleNamespace(content=content, model=f"fake-{tier}", provider="fake")

        def verify(candidate, *_args, issue_sink, **_kwargs):
            verify_calls.append(candidate)
            # 模拟另一条并发 hero 写入共享日志，不能串成当前图的失败原因。
            notes.append("marketing:qc:hero-failed:OTHER-IMAGE")
            if candidate in verify_raises:
                raise ValueError("verify unavailable")
            if candidate in failures:
                issue_sink.append(f"issue-{candidate.decode()}")
                return False
            return True

        def gate(candidate, *_):
            gate_calls.append(candidate)
            if candidate in gate_raises:
                raise ValueError("gate unavailable")
            return candidate not in gate_failures

        def persist(parts, task_id, draft_id, workspace_id):
            assert (task_id, draft_id, workspace_id) == (11, 22, "offline")
            attempts.extend(parts)
            if parts[0].content in save_fails:
                raise OSError("fake persistence failure")
            saved.extend(parts)
            return [f"preview:{part.content.decode()}" for part in parts]

        monkeypatch.setattr(service, "_marketing_render", render)
        monkeypatch.setattr(service, "_marketing_candidate_is_clean", verify)
        monkeypatch.setattr(service, "_marketing_hero_margins_ok", gate)
        monkeypatch.setattr(service, "_persist_media_for_preview", persist)
        # 通过真实白底/逐件白底入口构造 render，仅隔离排版和图像 I/O。
        if target != "hero":
            from wh_local.modules.product_processing.domain import detail_specs

            monkeypatch.setattr(service, "_marketing_white_main_from_bytes", lambda *_, **__: b"")
            monkeypatch.setattr(service, "_marketing_extra_crop_complete", lambda *_: True)
            monkeypatch.setattr(service, "_marketing_reference_score", lambda *_: 0.0)
            monkeypatch.setattr(service, "_marketing_vision_data_url", lambda *_: "offline-crop")
            monkeypatch.setattr(service, "_marketing_lock_references", lambda *_, **__: ["offline-ref"])
            monkeypatch.setattr(detail_specs, "crop_reference_bytes", lambda *_, **__: b"crop")
            monkeypatch.setattr(detail_specs, "png_data_url", lambda *_: "offline-crop")
            monkeypatch.setattr(marketing_pipeline, "compose", lambda **_: b"")

        def render_blocks(*, render, refs, plan, **_kwargs):
            if target != "hero" and plan.template != "white_main":
                return {}
            if target == "extra-white" and refs == ["offline-ref"]:
                return {}
            if expected_error:
                with pytest.raises(expected_error):
                    render("offline prompt", refs, count)
                result.append(None)
            else:
                result.append(render("offline prompt", refs, count))
            raise _RenderFinished

        result = []
        monkeypatch.setattr(marketing_pipeline, "render_blocks", render_blocks)
        with pytest.raises(_RenderFinished):
            service._generate_marketing_images(
                11, 22, title="Plain product", category="Home", reference_urls=["offline-ref"],
                workspace_id="offline", templates=["side_rail"], ai_notes=notes,
                distinct_items=[
                    {"name": "main", "bbox": [0.0, 0.0, 0.5, 1.0], "primary": True},
                    {"name": "extra", "bbox": [0.55, 0.10, 0.90, 0.90]},
                ] if target == "extra-white" else None,
                item_source_url="offline-ref" if target == "extra-white" else "",
            )
        assert {part.content for part in saved} == set(filter(None, photos)) - set(save_fails)
        assert all(part.library_only for part in saved)
        assert all(part.stage in {"marketing_candidate", "marketing_rejected"} for part in saved)
        if result[0] and result[0] not in save_fails:
            selected = next(part for part in saved if part.content == result[0])
            assert selected.stage == "marketing_candidate"
            assert selected.review_status == ("clear" if target == "hero" else "")
            assert selected.review_reason == ""
        return SimpleNamespace(result=result[0], saved={part.content: part for part in saved},
                               notes=notes, render_calls=render_calls, verify_calls=verify_calls,
                               gate_calls=gate_calls, budget=budget, attempts=attempts)

    return run


@pytest.mark.parametrize("target", ["white", "extra-white"])
def test_white_without_verify_accepts_retry_after_empty_initial(render_harness, target):
    out = render_harness([b"", b"good"], target=target)
    assert out.result == b"good"
    assert not out.verify_calls
    assert out.gate_calls == [b"good"]
    assert set(out.saved) == {b"good"}
    assert out.saved[b"good"].review_status == ""
    assert out.budget.used == len(out.render_calls) == 2
    assert any(note.startswith("marketing:qc-retry:result:pass:") for note in out.notes)


@pytest.mark.parametrize("target", ["white", "extra-white"])
def test_white_without_verify_rejects_retry_failing_gate(render_harness, target):
    out = render_harness([b"", b"bad"], target=target, gate_failures={b"bad"})
    assert out.result == b""
    assert not out.verify_calls
    assert out.gate_calls == [b"bad"]
    assert out.saved[b"bad"].review_status == "qc_failed"
    assert out.saved[b"bad"].review_reason.startswith("local-gate:")
    assert out.budget.used == len(out.render_calls) == 2
    assert "marketing:qc-retry:rejected-local-gate" in out.notes


@pytest.mark.parametrize("target", ["white", "extra-white"])
def test_white_without_verify_does_not_retry_without_budget(render_harness, target):
    out = render_harness([b""], target=target, budget_total=5)
    assert out.result == b""
    assert not out.saved and not out.verify_calls and not out.gate_calls
    assert out.budget.used == len(out.render_calls) == 1
    assert any(note.startswith("marketing:qc-retry:skipped:budget-exhausted:") for note in out.notes)


def test_verify_failure_then_retry_success_preserves_rejected(render_harness):
    out = render_harness([b"bad", b"good"], failures={b"bad"})
    assert out.result == b"good"
    assert set(out.saved) == {b"bad", b"good"}
    rejected = out.saved[b"bad"]
    assert rejected.library_only and rejected.review_status == "qc_failed"
    assert rejected.review_reason == "verify: issue-bad"
    assert rejected.model == "fake-highest"
    assert out.verify_calls == [b"bad", b"good"]
    assert out.budget.used == len(out.render_calls) == 2
    assert "issue-bad" in out.render_calls[1][1]
    assert "OTHER-IMAGE" not in out.render_calls[1][1]


def test_all_failed_candidates_keep_their_own_reason(render_harness):
    out = render_harness([b"bad1", b"bad2", b"retry"], failures={b"bad1", b"bad2", b"retry"}, count=2)
    assert out.result == b""
    assert set(out.saved) == {b"bad1", b"bad2", b"retry"}
    for candidate, part in out.saved.items():
        assert part.library_only and part.review_status == "qc_failed"
        assert part.review_reason == f"verify: issue-{candidate.decode()}"
    assert set(out.verify_calls) == {call[0] for call in out.render_calls}
    assert len(out.verify_calls) == 3
    assert out.budget.used == len(out.render_calls) == 3


def test_gate_failures_in_initial_and_retry_are_retained(render_harness):
    out = render_harness([b"gate1", b"gate2"], gate_failures={b"gate1", b"gate2"})
    assert out.result == b""
    assert set(out.saved) == {b"gate1", b"gate2"}
    assert not out.verify_calls
    for part in out.saved.values():
        assert part.library_only and part.review_status == "qc_failed"
        assert part.review_reason.startswith("local-gate:")
    assert out.budget.used == len(out.gate_calls) == len(out.render_calls) == 2


def test_unselected_unverified_candidate_is_library_only_not_failed(render_harness):
    out = render_harness([b"chosen", b"unused"], count=2)
    assert out.result in {b"chosen", b"unused"}
    assert set(out.saved) == {b"chosen", b"unused"}
    assert out.verify_calls == [out.result]
    part = next(part for candidate, part in out.saved.items() if candidate != out.result)
    assert part.library_only and part.review_status == "" and part.review_reason == ""
    assert out.budget.used == len(out.render_calls) == 2


def test_failed_candidate_then_other_candidate_passes_without_extra_render(render_harness):
    out = render_harness([b"bad", b"good"], failures={b"bad"}, count=2)
    assert out.result == b"good"
    assert set(out.saved) == {b"bad", b"good"}
    assert out.saved[b"bad"].library_only
    assert out.saved[b"bad"].review_status == "qc_failed"
    assert out.saved[b"bad"].review_reason == "verify: issue-bad"
    assert out.budget.used == len(out.render_calls) == 2


def test_gate_reject_and_selected_success_are_separate(render_harness):
    out = render_harness([b"gate", b"good"], gate_failures={b"gate"}, count=2)
    assert out.result == b"good"
    assert set(out.saved) == {b"gate", b"good"}
    assert out.saved[b"gate"].review_status == "qc_failed"
    assert out.verify_calls == [b"good"]
    assert out.budget.used == 2


def test_persist_failure_does_not_empty_selected_or_stop_other_saves(render_harness, caplog):
    out = render_harness([b"bad1", b"bad2", b"good"], failures={b"bad1", b"bad2"},
                         count=2, save_fails={b"bad1"})
    assert out.result == b"good"
    assert set(out.saved) == {b"bad2", b"good"}
    assert len(out.attempts) == 3
    assert "marketing candidate persist failed" in caplog.text
    assert "marketing:candidate:persist-failed:qc_failed:OSError" in out.notes
    assert out.budget.used == 3

    selected_save_failed = render_harness(
        [b"bad1", b"bad2", b"good"], failures={b"bad1", b"bad2"},
        count=2, save_fails={b"good"},
    )
    assert selected_save_failed.result == b"good"
    assert set(selected_save_failed.saved) == {b"bad1", b"bad2"}
    assert len(selected_save_failed.attempts) == 3
    assert "marketing:candidate:persist-failed:clear:OSError" in selected_save_failed.notes
    assert selected_save_failed.budget.used == 3


@pytest.mark.parametrize("phase", ["initial-gate", "retry-gate", "retry-verify"])
def test_check_exception_still_preserves_all_generated_candidates(render_harness, phase):
    kwargs = {"gate_raises": {b"first"}} if phase == "initial-gate" else {
        "failures": {b"first"},
        "gate_raises" if phase == "retry-gate" else "verify_raises": {b"retry"},
    }
    photos = [b"first"] if phase == "initial-gate" else [b"first", b"retry"]
    out = render_harness(photos, expected_error=ValueError, **kwargs)
    assert out.result is None
    assert set(out.saved) == set(photos)
    for candidate, part in out.saved.items():
        assert part.library_only
        # 检查异常不是明确拒绝，不应误写成质检失败或通过。
        if candidate == b"first" and phase != "initial-gate":
            assert part.review_status == "qc_failed"
            assert part.review_reason == "verify: issue-first"
        else:
            assert part.review_status == "" and part.review_reason == ""


def test_verify_exception_is_unchecked_not_qc_failed(render_harness):
    out = render_harness([b"unchecked", b"good"], verify_raises={b"unchecked"})
    assert out.result == b"good"
    assert set(out.saved) == {b"unchecked", b"good"}
    part = out.saved[b"unchecked"]
    assert part.library_only and part.review_status == "" and part.review_reason == ""
    assert out.budget.used == 2
