from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from wh_local.modules.product_processing import doubao_ark
from wh_local.modules.product_processing.domain import image_budget, marketing_gen, marketing_pipeline
from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy
from wh_local.modules.product_processing.service import ProductProcessingService


def test_composed_batch_messages_include_refs_labels_and_rules() -> None:
    items = [
        {
            "template": "feature_cards",
            "skeleton": "S4",
            "composed_url": "data:image/jpeg;base64,AA",
            "set_count": 1,
            "people_ok": True,
            "usage_action": "",
        },
        {
            "template": "headline_hero",
            "skeleton": "S2",
            "composed_url": "data:image/jpeg;base64,BB",
            "set_count": 1,
            "people_ok": False,
            "usage_action": "open the box",
        },
    ]
    messages = marketing_gen.build_composed_batch_messages(["ref1", "ref2"], items)

    assert messages[0]["role"] == "system"
    content = messages[1]["content"]
    urls = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
    assert urls == ["ref1", "ref2", "data:image/jpeg;base64,AA", "data:image/jpeg;base64,BB"]
    texts = "\n".join(part["text"] for part in content if part["type"] == "text")
    assert "Image 0 — template: feature_cards, layout: S4" in texts
    assert "Image 1 — template: headline_hero, layout: S2" in texts
    assert "numbered part locators" in texts
    assert "Prefer copy on the left and product on the right" in texts
    assert "open the box" in texts
    assert texts.count("Return ONLY JSON") == 1
    assert '"items"' in texts


def test_parse_composed_batch_response_handles_partial_and_invalid() -> None:
    text = (
        '```json\n{"items": ['
        '{"index": 0, "pass": true, "issues": []}, '
        '{"index": 1, "pass": false, "issues": ["headline overlaps product"]}, '
        '{"index": 9, "pass": true, "issues": []}, '
        '{"index": 2, "pass": "yes", "issues": []}'
        "]}\n```"
    )
    assert marketing_gen.parse_composed_batch_response(text, 4) == {
        0: (True, []),
        1: (False, ["headline overlaps product"]),
    }
    duplicate = (
        '{"items": ['
        '{"index": 0, "pass": true, "issues": []}, '
        '{"index": 1, "pass": false, "issues": ["a"]}, '
        '{"index": 1, "pass": true, "issues": []}'
        "]}"
    )
    assert marketing_gen.parse_composed_batch_response(duplicate, 2) == {0: (True, [])}
    assert marketing_gen.parse_composed_batch_response("not json", 4) == {}


def _batch_service(monkeypatch) -> ProductProcessingService:
    service = object.__new__(ProductProcessingService)
    monkeypatch.setattr(
        service,
        "_marketing_vision_data_url",
        lambda content: "data:image/jpeg;base64," + content.decode("ascii"),
    )
    return service


def _batch_items(count: int = 2) -> list[dict]:
    templates = ["feature_cards", "infographic_hero", "infographic_details", "headline_hero"]
    return [
        {
            "template": templates[index],
            "skeleton": "S1",
            "composed": f"img{index}".encode("ascii"),
            "reference_urls": ["ref"],
            "set_count": 1,
            "people_ok": True,
            "usage_action": "",
        }
        for index in range(count)
    ]


def test_marketing_qc_composed_batch_uses_one_vision_call(monkeypatch) -> None:
    service = _batch_service(monkeypatch)
    calls: list[list[dict]] = []

    class FakeArk:
        def __init__(self, **_kwargs) -> None:
            pass

        def complete(self, messages, timeout=None):
            calls.append(messages)
            return (
                '{"items": [{"index": 0, "pass": true, "issues": []}, '
                '{"index": 1, "pass": false, "issues": ["copy covers product"]}]}'
            )

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", FakeArk)
    notes: list[str] = []
    verdicts = service._marketing_qc_composed_batch(_batch_items(2), notes)

    assert len(calls) == 1
    assert verdicts == {0: (True, []), 1: (False, ["copy covers product"])}
    assert "marketing:qc:composed-batch:parsed:2/2:pass:1" in notes


@pytest.mark.parametrize("people_ok,set_count,issues,expected", [
    (True, 1, ["Visible face"], True),
    (True, 1, ["Visible face", "Copy covers product"], False),
    (True, 1, ["Visible face with distorted features"], False),
    (False, 1, ["Visible face"], False),
    (True, 2, ["Visible face"], False),
])
def test_face_visibility_alone_passes_only_in_people_enabled_qc(
    monkeypatch, people_ok, set_count, issues, expected,
) -> None:
    service = _batch_service(monkeypatch)
    verdict = {"pass": False, "issues": issues}

    def complete(messages, **_kwargs):
        if '"items"' in messages[1]["content"][-1]["text"]:
            return json.dumps({"items": [{"index": 0, **verdict}, {"index": 1, **verdict}]})
        return json.dumps(verdict)

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", lambda **_: SimpleNamespace(complete=complete))
    assert service._marketing_verify_candidate(
        b"photo", ["ref"], "S1", people_ok=people_ok, set_count=set_count,
    ) is expected
    assert service._marketing_qc_composed(
        b"photo", ["ref"], "infographic_details", "S1", people_ok=people_ok, set_count=set_count,
    ) == (expected, [] if expected else issues)

    items = _batch_items()
    items[0].update(people_ok=people_ok, set_count=set_count)
    items[1]["people_ok"] = False
    assert service._marketing_qc_composed_batch(items) == {
        0: (expected, [] if expected else issues), 1: (False, issues),
    }


def test_marketing_qc_composed_batch_falls_back_on_error_or_invalid(monkeypatch) -> None:
    service = _batch_service(monkeypatch)
    notes: list[str] = []

    class ErrorArk:
        def __init__(self, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs):
            raise RuntimeError("offline")

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", ErrorArk)
    assert service._marketing_qc_composed_batch(_batch_items(2), notes) == {}
    assert "marketing:qc:composed-batch:fallback:RuntimeError" in notes

    class InvalidArk:
        def __init__(self, **_kwargs) -> None:
            pass

        def complete(self, *_args, **_kwargs):
            return "not json"

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", InvalidArk)
    assert service._marketing_qc_composed_batch(_batch_items(2), notes) == {}
    assert "marketing:qc:composed-batch:fallback:invalid" in notes
    assert service._marketing_qc_composed_batch(_batch_items(1), notes) == {}


def test_marketing_validate_composed_accepts_precomputed_initial_verdict() -> None:
    service = object.__new__(ProductProcessingService)

    def forbidden(*_args, **_kwargs):
        pytest.fail("批量终检已给出结论时不应重复单张终检")

    service._marketing_qc_composed = forbidden
    notes: list[str] = []
    result = service._marketing_validate_composed(
        b"composed", ["ref"], "feature_cards", "S4",
        recompose=lambda *_args: pytest.fail("pass verdict must not recompose"),
        alternatives=[], ai_notes=notes, initial_verdict=(True, []),
    )
    assert result == b"composed"

    result = service._marketing_validate_composed(
        b"composed", ["ref"], "feature_cards", "S4",
        recompose=lambda *_args: pytest.fail("wrong product must not recompose"),
        alternatives=[], ai_notes=notes,
        initial_verdict=(False, ["wrong product identity"]),
    )
    assert result == b""
    assert "marketing:feature_cards:hard-reject:composed-qc" in notes


def _white_photo() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (800, 800), (255, 255, 255)).save(buffer, format="JPEG")
    return buffer.getvalue()


def test_generate_marketing_images_merges_composed_qc_for_all_layouts(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import dimension_source_reuse

    service = object.__new__(ProductProcessingService)
    service.repository = SimpleNamespace(list_source_images=lambda **_kwargs: [])
    service._raise_if_task_stopped = lambda *_args, **_kwargs: None
    service._marketing_media_processor = lambda: object()
    service._marketing_pick_references = lambda values, **_kwargs: list(values)[:1]
    service._marketing_reference_bytes = lambda _value: b""
    service._marketing_category_id = lambda **_kwargs: "general"
    service._ensure_marketing_layout_plan = lambda *_args, **_kwargs: {}
    service._marketing_copy_set = lambda _title, _category, templates, **_kwargs: {
        key: MarketingCopy(headline=f"T {key}", subline="", bullets=["A"])
        for key in templates
    }
    service._marketing_judge_reference_urls = lambda _refs: ["data:image/jpeg;base64,AA"]
    service._marketing_note_reference_distance = lambda *_args, **_kwargs: None
    service._marketing_white_main_from_bytes = lambda _content: b""
    service._marketing_white_main_from_reference = lambda _value: b""
    service._marketing_reference_score = lambda _content: 1.0
    service._marketing_extra_white_mains = lambda **_kwargs: []
    service._marketing_detail_parts = lambda _hero, _notes: []
    service._marketing_callout_parts = lambda _hero, _notes, *, limit: []
    service._marketing_has_chinese = lambda _content: False
    service._persist_media_for_preview = (
        lambda media, *_args, **_kwargs: [f"preview://{media[0].stage}"]
    )
    monkeypatch.setattr(image_budget, "budget_for", lambda *_args: image_budget.ImageBudget(20))
    monkeypatch.setattr(
        doubao_ark,
        "DoubaoArkClient",
        lambda **_kwargs: SimpleNamespace(
            complete=lambda *_args, **_call_kwargs: '{"scores": [0, 1], "best": 1}'
        ),
    )
    monkeypatch.setattr(
        dimension_source_reuse,
        "clean_product_canvas",
        lambda *_args, **_kwargs: _white_photo(),
    )
    monkeypatch.setattr(marketing_pipeline, "render_hero_block", lambda *_args, **_kwargs: b"hero")
    monkeypatch.setattr(
        marketing_pipeline,
        "render_blocks",
        lambda **_kwargs: {"hero": b"hero", "details": [], "detail_source": "label"},
    )
    monkeypatch.setattr(marketing_pipeline, "compose", lambda **_kwargs: b"jpeg")

    batch_calls: list[list[dict]] = []
    single_calls: list[str] = []

    def fake_batch(items, notes=None):
        batch_calls.append(items)
        return {index: (True, []) for index in range(len(items))}

    def fake_single(_image, _refs, template, *_args, **_kwargs):
        single_calls.append(template)
        return True, []

    service._marketing_qc_composed_batch = fake_batch
    service._marketing_qc_composed = fake_single
    notes: list[str] = []

    values, _white = service._generate_marketing_images(
        1, 2, title="Pliers", category="", reference_urls=["https://img.example/a.jpg"],
        workspace_id="local",
        templates=["feature_cards", "infographic_hero", "infographic_details"],
        ai_notes=notes,
    )

    assert len(batch_calls) == 1
    assert [item["template"] for item in batch_calls[0]] == [
        "feature_cards", "infographic_hero", "infographic_details",
    ]
    assert single_calls == []
    assert len(values) == 3
    assert values[0] == "preview://marketing_infographic_hero"
    assert "marketing:feature_cards:composed-batch:pass" in notes
    assert "marketing:infographic_details:composed-batch:pass" in notes
