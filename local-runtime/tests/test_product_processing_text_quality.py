from __future__ import annotations

import socket
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import wh_local.modules.product_processing.service as service_module
from wh_local.data_collection.public_image_fetch import FetchedPublicImage, PublicImageFetchError
from wh_local.modules.product_processing.domain import policy as policy_module
from wh_local.modules.product_processing.doubao_vision import (
    DoubaoVisionError,
    SubjectAnalysis,
)
from wh_local.modules.product_processing.doubao_text import (
    DoubaoTextError,
    DoubaoTextResult,
)
from wh_local.modules.product_processing.service import (
    GridImageOutput,
    ProductProcessingService,
)


VALID_DESCRIPTION = "\n".join(
    [
        "- VERIFIED STEEL BUILD: Confirmed stainless steel construction supports dependable everyday drink service while preserving the source-supported product identity and clean travel mug shape.",
        "- PRACTICAL DRINK USE: The mug is suited to routine beverage use at a desk, during a commute, or in other ordinary daily settings.",
        "- CONFIRMED CAPACITY SIZE: The verified 500 ml capacity provides a clear volume reference without adding unsupported dimensions or package claims.",
        "- SIMPLE DAILY HANDLING: The straightforward mug format is easy to place, carry, and incorporate into a regular beverage routine with normal care.",
        "- USEFUL PORTABLE FORMAT: Its travel-oriented form combines the confirmed capacity and construction in one practical item for supported on-the-go use.",
    ]
)


def test_marketing_image_budgets_are_independent_per_product_and_reset_per_run() -> None:
    from wh_local.modules.product_processing.domain import image_budget

    image_budget.reset_budget(91001, [91002, 91003])
    first = image_budget.budget_for(91001, 91002)
    other = image_budget.budget_for(91001, 91003)

    assert first is image_budget.budget_for(91001, 91002)
    assert first is not other
    assert first.try_reserve() is True
    assert first.used == 1
    assert other.used == 0
    assert image_budget.peek_budget(91001, 91002) is first
    assert image_budget.peek_budget(91001, 91003) is other

    image_budget.reset_budget(91001, [91002])
    assert image_budget.budget_for(91001, 91002) is not first
    assert image_budget.budget_for(91001, 91003) is other


def test_image_budget_legacy_counter_and_note() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    budget = ImageBudget(2)
    budget.release()
    assert (budget.total, budget.used, budget.remaining) == (2, 0, 2)
    assert budget.try_reserve() is True
    assert budget.try_reserve() is True
    assert budget.try_reserve() is False
    assert budget.note() == "budget:2/2≈0.03"
    budget.release()
    assert (budget.used, budget.remaining) == (1, 1)
    assert ImageBudget(0).total == 1


def test_image_budget_scopes_protect_own_slots_and_share_free_capacity() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(6)
    root.protect("detail", 2)
    root.protect("person", 1)
    detail = root.scope("detail")
    person = root.scope("person")
    assert detail is root.scope("detail")
    assert (root.remaining, detail.remaining, person.remaining) == (3, 5, 4)
    assert all(root.try_reserve() for _ in range(3))
    assert root.try_reserve() is False
    assert all(detail.try_reserve() for _ in range(2))
    assert detail.try_reserve() is False
    assert person.try_reserve() is True
    assert person.try_reserve() is False
    assert (root.used, detail.used, person.used) == (6, 2, 1)
    assert detail.total == person.total == root.total == 6
    assert detail.note() == "budget:2/6≈0.03"
    assert root.note() == "budget:6/6≈0.09"

    root.release()
    assert detail.try_reserve() is True
    assert (root.used, detail.used, detail.remaining) == (6, 3, 0)


def test_image_budget_protect_replaces_remaining_and_clamps_without_stealing() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(5)
    assert root.try_reserve() is True
    root.protect("a", 2)
    root.protect("a", 2)
    assert root.remaining == 2
    root.protect("b", 100)
    assert root.remaining == 0
    root.protect("a", 100)
    assert root.scope("a").remaining == 2
    assert root.scope("b").remaining == 2
    root.protect("a", 1)
    assert root.remaining == 1
    root.protect("a", -10)
    assert root.remaining == 2
    root.protect("b", 0)
    assert root.remaining == 4


@pytest.mark.parametrize("release_order", [(0, 1), (1, 0)])
def test_image_budget_out_of_order_refunds_restore_protection_conservatively(release_order) -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(3)
    root.protect("detail", 1)
    requests = [root.scope("detail"), root.scope("detail")]
    assert all(request.try_reserve() for request in requests)
    assert root.try_reserve() is True
    requests[release_order[0]].release()
    assert (root.used, root.remaining, requests[0].remaining) == (2, 0, 1)
    assert root.try_reserve() is False
    requests[release_order[1]].release()
    assert (root.used, root.remaining, requests[0].remaining) == (1, 1, 2)
    requests[0].release()
    assert root.used == 1


def test_image_budget_refunds_cannot_release_another_owners_usage() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(2)
    a, b = root.scope("a"), root.scope("b")
    assert a.try_reserve() is True
    root.release()
    b.release()
    assert (root.used, a.used, root.remaining) == (1, 1, 1)
    assert root.try_reserve() is True
    a.release()
    a.release()
    assert (root.used, a.used, root.remaining) == (1, 0, 1)
    root.release()
    root.release()
    assert root.used == 0


def test_image_budget_unprotect_frees_remaining_and_late_refund_stays_shared() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(4)
    root.protect("a", 3)
    a = root.scope("a")
    assert a.try_reserve() is True
    root.unprotect("missing")
    assert root.remaining == 1
    root.unprotect("a")
    root.unprotect("a")
    assert (root.used, root.remaining, a.remaining) == (1, 3, 3)
    a.release()
    assert (root.used, root.remaining, a.remaining) == (0, 4, 4)
    assert all(root.try_reserve() for _ in range(4))
    assert a.try_reserve() is False


def test_image_budget_reprotect_after_consumption_restores_without_exceeding_total() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(4)
    root.protect("a", 2)
    a = root.scope("a")
    assert all(a.try_reserve() for _ in range(2))
    root.protect("a", 2)
    assert root.remaining == 0
    a.release()
    a.release()
    assert (root.used, root.remaining, a.remaining) == (0, 0, 4)
    assert all(a.try_reserve() for _ in range(4))
    assert a.try_reserve() is False
    assert root.used == root.total


def test_image_budget_unprotect_then_reprotect_does_not_revive_old_protection() -> None:
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(3)
    a = root.scope("a")
    root.protect("a", 1)
    assert a.try_reserve() is True
    root.unprotect("a")
    root.protect("a", 1)
    a.release()
    assert (root.used, root.remaining, a.remaining) == (0, 2, 3)


@pytest.mark.parametrize("round_index", range(10))
def test_image_budget_multiple_scopes_concurrently_never_exceed_total(round_index) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(20)
    root.protect("detail", 4)
    root.protect("person", 4)
    owners = [root, root.scope("detail"), root.scope("person")]
    barrier = threading.Barrier(24)

    def reserve(index):
        owner = owners[(index + round_index) % 3]
        barrier.wait(timeout=10)
        return owner, sum(owner.try_reserve() for _ in range(20))

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(reserve, range(24)))
    assert sum(count for _, count in results) == root.used == root.total
    assert sum(count for owner, count in results if owner is root) <= 12
    assert owners[1].used >= 4
    assert owners[2].used >= 4
    assert all(owner.remaining == 0 for owner in owners)


def test_image_budget_concurrent_failure_refunds_preserve_other_protection() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(12)
    root.protect("active", 8)
    root.protect("waiting", 4)
    active = root.scope("active")
    assert all(active.try_reserve() for _ in range(8))
    barrier = threading.Barrier(8)

    def retry(_index):
        barrier.wait(timeout=10)
        for _ in range(100):
            active.release()
            assert root.try_reserve() is False
            assert active.try_reserve() is True
        active.release()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(retry, range(8)))
    assert (root.used, active.used, root.remaining) == (0, 0, 0)
    assert (active.remaining, root.scope("waiting").remaining) == (8, 4)
    root.unprotect("active")
    assert root.remaining == 8


def test_image_budget_concurrent_protect_unprotect_reserve_and_refund_conserve_capacity() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    root = ImageBudget(11)
    barrier = threading.Barrier(8)

    def change_budget(index):
        key = str(index % 3)
        owner = root if index == 0 else root.scope(key)
        barrier.wait(timeout=10)
        for step in range(150):
            root.protect(key, step % 5)
            if owner.try_reserve():
                owner.release()
            if step % 3 == 0:
                root.unprotect(key)
            with root._lock:
                assert root._used == root._direct_used + sum(s._used for s in root._scopes.values())
                assert 0 <= root._used <= root.total
                assert root._free_locked() >= 0
                assert all(0 <= s._protected_used <= s._used for s in root._scopes.values())

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(change_budget, range(8)))
    assert root.used == 0
    for index in range(3):
        root.unprotect(str(index))
    assert root.remaining == root.total


def test_image_budget_scopes_preserve_registry_identity_isolation_and_reset(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import image_budget

    monkeypatch.setattr(image_budget, "_REGISTRY", {})
    first = image_budget.budget_for(1, 2, total=5)
    other_product = image_budget.budget_for(1, 3, total=5)
    other_task = image_budget.budget_for(2, 2, total=5)
    first.protect("detail", 2)
    assert first.scope("detail").try_reserve() is True
    assert first is image_budget.budget_for(1, 2, total=100)
    assert first is image_budget.peek_budget(1, 2)
    assert (first.used, first.remaining) == (1, 3)
    assert other_product.used == other_task.used == 0
    assert other_product.remaining == other_task.remaining == 5
    assert image_budget.peek_budget(None, 2) is None
    assert image_budget.peek_budget(1, None) is None
    assert image_budget.peek_budget(1, 100) is None
    image_budget.reset_budget(1, [2])
    assert image_budget.peek_budget(1, 2) is None
    assert image_budget.budget_for(1, 2) is not first
    assert image_budget.peek_budget(1, 3) is other_product
    assert image_budget.peek_budget(2, 2) is other_task


def test_doubao_source_image_download_retries_transient_failure(monkeypatch) -> None:
    service = object.__new__(ProductProcessingService)
    service._source_data_url_cache = {}
    service._source_data_url_lock = threading.Lock()
    calls = 0

    def fetcher(_url: str, **_kwargs) -> FetchedPublicImage:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PublicImageFetchError("temporary CDN failure")
        return FetchedPublicImage(b"\xff\xd8\xffimage", "image/jpeg", _url)

    service._public_image_fetcher = fetcher
    monkeypatch.setattr(service_module.time, "sleep", lambda _seconds: None)

    value = service._image_to_data_url("https://example.com/source.jpg")

    assert value.startswith("data:image/jpeg;base64,")
    assert calls == 3
    assert service._image_to_data_url("https://example.com/source.jpg") == value
    assert calls == 3


def test_doubao_source_image_download_uses_hardened_fetcher_behind_proxy_fake_ip(
    monkeypatch,
) -> None:
    service = object.__new__(ProductProcessingService)
    service._source_data_url_cache = {}
    service._source_data_url_lock = threading.Lock()
    calls: list[str] = []

    monkeypatch.setattr(
        policy_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.30", 443))
        ],
    )

    def fetcher(url: str, **_kwargs) -> FetchedPublicImage:
        calls.append(url)
        return FetchedPublicImage(b"\xff\xd8\xffimage", "image/jpeg", url)

    service._public_image_fetcher = fetcher

    value = service._image_to_data_url("https://cbu01.alicdn.com/source.jpg")

    assert value.startswith("data:image/jpeg;base64,")
    assert calls == ["https://cbu01.alicdn.com/source.jpg"]


def test_local_source_download_uses_hardened_fetcher_behind_proxy_fake_ip(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        policy_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.30", 443))
        ],
    )
    calls: list[str] = []

    def fetcher(url: str, **_kwargs) -> FetchedPublicImage:
        calls.append(url)
        return FetchedPublicImage(b"\xff\xd8\xffimage", "image/jpeg", url)

    monkeypatch.setattr(service_module, "fetch_public_image", fetcher)

    content = ProductProcessingService._local_source_bytes(
        "https://cbu01.alicdn.com/source.jpg"
    )

    assert content == b"\xff\xd8\xffimage"
    assert calls == ["https://cbu01.alicdn.com/source.jpg"]


def test_persistent_vision_cache_uses_actual_image_content_and_workspace() -> None:
    repository = _PersistentCacheRepository()
    provider_calls = 0

    class _VisionClient:
        last_attempt_count = 0

        def recognize_subject(self, _data_urls, _source_title):
            nonlocal provider_calls
            provider_calls += 1
            self.last_attempt_count = 1
            return SubjectAnalysis(
                sellable_subject="travel mug",
                subject_explanation="The mug is the complete foreground product.",
                visible_attributes=("blue body",),
                excluded_elements=("table",),
                confidence="high",
                uncertainty_reason="",
            )

    def build_service(content: bytes, workspace_id: str) -> ProductProcessingService:
        service = object.__new__(ProductProcessingService)
        service.repository = repository
        service._source_data_url_cache = {}
        service._source_data_url_lock = threading.Lock()
        service._doubao_subject_cache = {}
        service._doubao_subject_cache_lock = threading.Lock()
        service._public_image_fetcher = lambda url, **_kwargs: FetchedPublicImage(
            content, "image/jpeg", url
        )
        service._doubao_vision_client = lambda: _VisionClient()
        service._attempt_state().workspace_id = workspace_id
        return service

    first = build_service(b"same-image", "workspace-a")
    second = build_service(b"same-image", "workspace-a")
    changed = build_service(b"changed-image", "workspace-a")
    other_workspace = build_service(b"same-image", "workspace-b")

    first._recognize_doubao_subject("https://example.com/source.jpg", "Travel Mug")
    second._recognize_doubao_subject("https://example.com/source.jpg", "Travel Mug")
    assert second._attempt_state().doubao_vision_cache_hit is True
    changed._recognize_doubao_subject("https://example.com/source.jpg", "Travel Mug")
    other_workspace._recognize_doubao_subject(
        "https://example.com/source.jpg", "Travel Mug"
    )

    assert provider_calls == 3


def test_recognize_doubao_subject_switches_model_only_for_marketing() -> None:
    from wh_local.modules.product_processing.doubao_ark import (
        MARKETING_VISION_MODEL_ID,
    )

    service = object.__new__(ProductProcessingService)
    service.repository = _PersistentCacheRepository()
    service._source_data_url_cache = {}
    service._source_data_url_lock = threading.Lock()
    service._doubao_subject_cache = {}
    service._doubao_subject_cache_lock = threading.Lock()
    service._image_to_data_url = lambda _url: "data:image/jpeg;base64,AA"
    service._attempt_state().workspace_id = "local"
    requested_models: list[str | None] = []

    class _Client:
        last_attempt_count = 0

        def recognize_subject(self, _data_urls, _source_title):
            self.last_attempt_count = 1
            return SubjectAnalysis(
                sellable_subject="travel mug",
                subject_explanation="The mug is the complete foreground product.",
                visible_attributes=(),
                excluded_elements=(),
                confidence="high",
                uncertainty_reason="",
            )

    def factory(model_id=None):
        requested_models.append(model_id)
        return _Client()

    service._doubao_vision_client = factory
    service._recognize_doubao_subject("https://example.com/source.jpg", "普通模式")
    service._recognize_doubao_subject(
        "https://example.com/source.jpg", "精选模式",
        vision_model_id=MARKETING_VISION_MODEL_ID,
    )

    assert requested_models == [None, MARKETING_VISION_MODEL_ID]


def _raw() -> dict:
    return {
        "source_url": "https://example.com/product",
        "source_image_urls": ["https://example.com/source.jpg"],
        "category": "Kitchen & Dining",
        "category_path": "Home & Kitchen > Kitchen & Dining",
        "source_attributes": [
            {"attribute_name_en": "Capacity", "value_name_en": "500 ml"},
            {"attribute_name_en": "Material", "value_name_en": "Stainless Steel"},
        ],
    }


class _PromptRepository:
    @staticmethod
    def prompts() -> dict[str, str]:
        return {
            "desc": (
                "CUSTOM OPERATOR DESCRIPTION RULE: emphasize the verified capacity before convenience.\n"
                "Product: {title}\nCategory: {category}\nOutput exactly five English bullet points."
            )
        }

    @staticmethod
    def active_prompt_template() -> None:
        return None


class _ReceiptRepository(_PromptRepository):
    def __init__(self) -> None:
        self.receipts: dict[str, dict] = {}

    def load_stage_receipt(self, _task_id, _item_id, stage, **_kwargs):
        return self.receipts.get(stage)

    def upsert_stage_receipt(
        self, _task_id, _item_id, stage, *, input_hash, output_data, **_kwargs
    ):
        receipt = {"input_hash": input_hash, "output": output_data}
        self.receipts[stage] = receipt
        return receipt

    def delete_invalid_stage_receipt(
        self, _task_id, _item_id, stage, *, expected_input_hash, **_kwargs
    ):
        receipt = self.receipts.get(stage)
        if receipt and receipt["input_hash"] != expected_input_hash:
            self.receipts.pop(stage, None)
            return True
        return False

    def delete_downstream_stage_receipts(
        self, _task_id, _item_id, stages, **_kwargs
    ):
        for stage in stages:
            self.receipts.pop(stage, None)
        return 0


class _PersistentCacheRepository(_ReceiptRepository):
    def __init__(self) -> None:
        super().__init__()
        self.receipts_by_task: dict[tuple[int, str], dict] = {}
        self.stage_cache: dict[tuple[str, str], dict] = {}

    def load_stage_receipt(self, task_id, _item_id, stage, **_kwargs):
        return self.receipts_by_task.get((int(task_id), str(stage)))

    def upsert_stage_receipt(
        self, task_id, _item_id, stage, *, input_hash, output_data, **_kwargs
    ):
        receipt = {"input_hash": input_hash, "output": output_data}
        self.receipts_by_task[(int(task_id), str(stage))] = receipt
        return receipt

    def delete_invalid_stage_receipt(
        self, task_id, _item_id, stage, *, expected_input_hash, **_kwargs
    ):
        key = (int(task_id), str(stage))
        receipt = self.receipts_by_task.get(key)
        if receipt and receipt["input_hash"] != expected_input_hash:
            self.receipts_by_task.pop(key, None)
            return True
        return False

    def delete_downstream_stage_receipts(
        self, task_id, _item_id, stages, **_kwargs
    ):
        for stage in stages:
            self.receipts_by_task.pop((int(task_id), str(stage)), None)
        return 0

    def get_ai_stage_cache(self, cache_key, *, workspace_id="local"):
        value = self.stage_cache.get((str(workspace_id), str(cache_key)))
        return {"output": value} if value is not None else None

    def save_ai_stage_cache(
        self,
        cache_key,
        *,
        workspace_id="local",
        output_data,
        **_kwargs,
    ):
        self.stage_cache.setdefault(
            (str(workspace_id), str(cache_key)),
            output_data,
        )


class _DoubaoListingClient:
    def __init__(self, result: DoubaoTextResult) -> None:
        self.result = result
        self.prompts: list[str] = []
        self.last_attempt_count = 1

    def generate_listing_text(self, prompt: str, *, validator=None) -> DoubaoTextResult:
        self.prompts.append(prompt)
        if validator is not None:
            validator(self.result)
        return self.result


def test_doubao_text_stage_uses_subject_json_and_source_facts_without_image(monkeypatch) -> None:
    service = object.__new__(ProductProcessingService)
    service.repository = _PromptRepository()
    client = _DoubaoListingClient(
        DoubaoTextResult(
            optimized_title="Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            description=VALID_DESCRIPTION,
            variant_translations=(),
            product_dimensions={},
        )
    )
    monkeypatch.setattr(service, "_doubao_text_client", lambda: client)
    assert not hasattr(ProductProcessingService, "_ai_client")

    result = service._generate_doubao_text(
        "500 ml Stainless Steel Travel Mug",
        "Kitchen & Dining",
        _raw(),
        "en",
        "US",
        [],
        vision_identity={
            "sellable_subject": "insulated stainless steel travel mug",
            "subject_explanation": "The foreground mug is the complete sellable product.",
            "visible_attributes": ["blue cylindrical body", "fitted lid"],
            "excluded_elements": ["table"],
            "confidence": "high",
            "uncertainty_reason": "",
        },
        needs_title=True,
        needs_description=True,
        needs_dimensions=False,
    )

    assert result["title"].startswith("Insulated Stainless Steel Travel Mug")
    prompt = client.prompts[0]
    assert "AUTHORITATIVE SUBJECT ANALYSIS FROM THE ORIGINAL 1688 IMAGE:" in prompt
    assert '"sellable_subject": "insulated stainless steel travel mug"' in prompt
    assert '"Capacity": "500 ml"' in prompt
    assert "data:image" not in prompt
    assert "image_url" not in prompt


def test_chinese_template_addition_is_translated_before_injection(monkeypatch) -> None:
    """含中文的模板附加词先翻译成目标语言再拼入生成提示词，避免 AI 复写中文被拒。"""
    service = object.__new__(ProductProcessingService)

    class _TemplateRepo(_PromptRepository):
        @staticmethod
        def active_prompt_template():
            return {
                "prompts": {
                    "title": "必须加入节日促销关键词，如七夕节送礼必备",
                    "desc": "必须加入节日促销关键词，如七夕节送礼必备",
                    "variant_values": "",
                }
            }

    service.repository = _TemplateRepo()
    monkeypatch.setattr(
        service,
        "_translate_prompt_addition",
        lambda text, lang: "Include holiday gift keywords such as Valentine's Day gift",
    )
    client = _DoubaoListingClient(
        DoubaoTextResult(
            optimized_title="Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            description=VALID_DESCRIPTION,
            variant_translations=(),
            product_dimensions={},
        )
    )
    monkeypatch.setattr(service, "_doubao_text_client", lambda: client)

    result = service._generate_doubao_text(
        "500 ml Stainless Steel Travel Mug",
        "Kitchen & Dining",
        _raw(),
        "en",
        "US",
        [],
        vision_identity={
            "sellable_subject": "insulated stainless steel travel mug",
            "subject_explanation": "The foreground mug is the complete sellable product.",
            "visible_attributes": ["blue cylindrical body", "fitted lid"],
            "excluded_elements": ["table"],
            "confidence": "high",
            "uncertainty_reason": "",
        },
        needs_title=True,
        needs_description=True,
        needs_dimensions=False,
    )

    assert result["title"].startswith("Insulated Stainless Steel Travel Mug")
    prompt = client.prompts[0]
    assert "Include holiday gift keywords such as Valentine's Day gift" in prompt
    assert "必须加入节日促销关键词" not in prompt


def test_doubao_text_dimension_scope_requests_complete_numeric_estimates(monkeypatch) -> None:
    service = object.__new__(ProductProcessingService)
    service.repository = _PromptRepository()
    client = _DoubaoListingClient(
        DoubaoTextResult(
            optimized_title="",
            description="",
            variant_translations=(),
            product_dimensions={
                "length_cm": 4.2,
                "width_cm": 2.9,
                "height_cm": 2.0,
                "weight_g": 20,
            },
        )
    )
    monkeypatch.setattr(service, "_doubao_text_client", lambda: client)

    result = service._generate_doubao_text(
        "42 mm Ivory Mahjong Tile Set",
        "Tabletop Games",
        _raw(),
        "en",
        "US",
        [],
        vision_identity={
            "sellable_subject": "home hand-play mahjong set",
            "subject_explanation": "The foreground tiles are the sellable product.",
            "visible_attributes": ["ivory-colored tiles"],
            "excluded_elements": ["background"],
            "confidence": "high",
            "uncertainty_reason": "",
        },
        needs_title=False,
        needs_description=False,
        needs_dimensions=True,
    )

    assert result["product_dimensions"]["length_cm"] == 4.2
    prompt = client.prompts[0]
    assert "return all four positive numeric fields" in prompt
    assert "Conservatively estimate only missing dimension values" in prompt
    assert "Do not use dimension estimates in the title or description" in prompt


def test_prompt_evidence_is_ordered_deduplicated_and_used_by_combined_cache(monkeypatch) -> None:
    raw = {
        **_raw(),
        "source_attributes": [
            {"name": "Material", "value": " Stainless   Steel "},
            {"attribute_name_en": "material", "value_name_en": "stainless steel"},
            {"name": "Capacity", "value": "500 ml"},
        ],
        "source_variant_records": [
            {"attributes": {"Color": " Blue ", "Size": "Large"}},
            {"attributes": {"color": "blue", "Pack": "Large"}},
        ],
        "stock": 999,
        "price": 123,
        "source_image_urls": ["https://example.com/mutable.jpg"],
    }
    evidence = ProductProcessingService._canonical_prompt_evidence(raw)
    assert evidence == {
        "source_attributes": [
            {"name": "Material", "value": "Stainless Steel"},
            {"name": "Capacity", "value": "500 ml"},
        ],
        "variant_attributes": [
            {"name": "Color", "value": "Blue"},
            {"name": "Size", "value": "Large"},
            {"name": "Pack", "value": "Large"},
        ],
    }
    assert ProductProcessingService._unique_variant_values(raw) == ["Blue", "Large"]
    size_text = ProductProcessingService._size_source_text(raw, "Travel Mug")
    assert size_text.count("Stainless Steel") == 1
    assert size_text.count("Large") == 2  # distinct ordered attributes remain evidence

def _process_service(monkeypatch) -> ProductProcessingService:
    service = object.__new__(ProductProcessingService)
    class _Repository:
        @staticmethod
        def prompts() -> dict[str, str]:
            return {}

        @staticmethod
        def active_prompt_template() -> None:
            return None

    service.repository = _Repository()
    # engine_status 会读 assets.root；这里不需要真实存储，给一个占位根目录。
    service.assets = SimpleNamespace(root=Path(tempfile.gettempdir()) / "pp-text-quality")
    monkeypatch.setattr(service_module, "product_policy_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *args, **kwargs: SubjectAnalysis(
            sellable_subject="travel mug",
            subject_explanation="The travel mug is the complete foreground sellable product.",
            visible_attributes=("cylindrical body",),
            excluded_elements=("background",),
            confidence="high",
            uncertainty_reason="",
        ),
    )
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "travel mug",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        },
        raising=False,
    )
    return service


def test_doubao_subject_precedes_independent_text_and_image_branches(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    order: list[str] = []
    captured: dict[str, object] = {}

    def recognize(*_args, **_kwargs) -> SubjectAnalysis:
        order.append("doubao")
        captured["vision_source_title"] = _args[1]
        return SubjectAnalysis(
            sellable_subject="rectangular bamboo cooling mat",
            subject_explanation="The foreground woven mat is the complete sellable product.",
            visible_attributes=("rectangular", "woven bamboo surface"),
            excluded_elements=("bed", "pillows"),
            confidence="high",
            uncertainty_reason="",
        )

    def combined(*_args, **kwargs):
        order.append("doubao-text")
        captured["text_source_title"] = _args[0]
        captured["combined_identity"] = kwargs["vision_identity"]
        return {
            "title": "Rectangular Bamboo Cooling Mat, Woven Summer Sleeping Pad",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "wrong GPT subject",
            "vision_preliminary_title": "Bamboo Cooling Mat",
            "product_dimensions": {},
        }

    def grid(*_args, **kwargs):
        order.append("gpt-image")
        captured["grid_identity"] = kwargs["vision_identity"]
        return GridImageOutput(
            carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_recognize_doubao_subject", recognize)
    monkeypatch.setattr(service, "_generate_doubao_text", combined)
    monkeypatch.setattr(service, "_generate_grid_images", grid)

    source_title = "1688 ORIGINAL TRAVEL MUG TITLE"
    draft = {
        **_draft(),
        "title": "PREVIOUSLY OPTIMIZED TITLE",
        "raw_payload": {**_raw(), "source_title": source_title},
    }
    result = service._process_one({"id": 1}, draft, _settings(), False, task_id=12)

    assert result["status"] == "completed"
    assert order[0] == "doubao"
    assert set(order[1:]) == {"doubao-text", "gpt-image"}
    assert result["result"]["vision_identity"]["sellable_subject"] == (
        "rectangular bamboo cooling mat"
    )
    assert captured["combined_identity"] == result["result"]["vision_identity"]
    assert captured["grid_identity"] == result["result"]["vision_identity"]
    assert captured["vision_source_title"] == draft["title"]
    assert captured["text_source_title"] == draft["title"]


def test_doubao_text_failure_keeps_gpt_image_result_and_requires_attention(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    captured: dict[str, str] = {}
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            DoubaoTextError(
                "text contract exhausted",
                error_kind="invalid_response",
                retryable=True,
                attempt_count=3,
            )
        ),
        raising=False,
    )

    def grid(*args, **kwargs):
        captured["title"] = args[3]
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_grid_images", grid)
    assert not hasattr(ProductProcessingService, "_generate_title")
    assert not hasattr(ProductProcessingService, "_generate_description")
    assert not hasattr(ProductProcessingService, "_translate_variant_values")
    assert not hasattr(ProductProcessingService, "_generate_size")

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "attention_required"
    assert len(result["result"]["carousel_image_paths"]) == 4
    assert result["result"]["provider_attempts"]["doubao_text"] == 3
    assert result["result"]["provider_status_classes"]["doubao_text"] == "invalid_response"
    assert result["result"]["text_generation"]["status"] == "failed"
    assert result["result"]["error_type"] == "text_invalid_response"
    assert result["result"]["text_failure_detail"] == "text contract exhausted"
    # 链接级失败对外统一话术；具体原因保留在 debug_hint 供排障。
    assert result["result"]["operator_hint"] == policy_module.FAILED_LINK_OPERATOR_HINT
    assert "text contract exhausted" in result["result"]["debug_hint"]
    assert captured["title"] == _draft()["title"]


def test_image_branch_never_uses_doubao_optimized_title(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    captured: dict[str, str] = {}
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "DOUBAO OPTIMIZED TITLE MUST NOT REACH IMAGE",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "travel mug",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        },
        raising=False,
    )

    def grid(*args, **kwargs):
        captured["title"] = args[3]
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_grid_images", grid)
    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["optimized_title"].startswith("DOUBAO OPTIMIZED")
    assert captured["title"] == _draft()["title"]


def test_low_confidence_subject_without_subject_blocks_all_gpt_calls(monkeypatch) -> None:
    """低置信且模型完全无法给出可售主体时仍拦截（极端兜底）。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: SubjectAnalysis(
            sellable_subject="",
            subject_explanation="No single sellable product could be identified.",
            visible_attributes=(),
            excluded_elements=("room",),
            confidence="low",
            uncertainty_reason="Nothing clearly sellable visible.",
        ),
    )
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *_args, **_kwargs: pytest.fail("GPT text must not run"),
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *_args, **_kwargs: pytest.fail("GPT image must not run"),
    )

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "attention_required"
    assert result["result"]["error_type"] == "vision_subject_low_confidence"
    assert result["result"]["retryable"] is True


def test_low_confidence_subject_with_subject_passes_automatically(monkeypatch) -> None:
    """低置信但模型已识别出可售主体（多色号/多件套等正常主图）直接放行，降低误杀。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: SubjectAnalysis(
            sellable_subject="possible textile item",
            subject_explanation="Several foreground objects may be sellable.",
            visible_attributes=(),
            excluded_elements=("room",),
            confidence="low",
            uncertainty_reason="Multiple products overlap.",
        ),
    )
    captured: dict[str, object] = {}

    def combined(*_args, **kwargs):
        captured["identity"] = kwargs["vision_identity"]
        return {
            "title": "Textile Item with Multi-Use Storage",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "possible textile item",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        }

    def grid(*_args, **kwargs):
        captured["grid_identity"] = kwargs["vision_identity"]
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_doubao_text", combined)
    monkeypatch.setattr(service, "_generate_grid_images", grid)

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["vision_identity"]["status"] == "accepted"
    assert result["result"]["vision_identity"]["confidence"] == "low"
    assert "subject_identity:low-confidence-pass" in result["result"]["ai_notes"]
    assert captured["identity"] == result["result"]["vision_identity"]
    assert captured["grid_identity"] == result["result"]["vision_identity"]


def test_low_confidence_subject_passes_when_user_confirms_sellable(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: SubjectAnalysis(
            sellable_subject="possible textile item",
            subject_explanation="Several foreground objects may be sellable.",
            visible_attributes=(),
            excluded_elements=("room",),
            confidence="low",
            uncertainty_reason="Multiple products overlap.",
        ),
    )
    captured: dict[str, object] = {}

    def combined(*_args, **kwargs):
        captured["identity"] = kwargs["vision_identity"]
        return {
            "title": "Textile Item with Multi-Use Storage",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "possible textile item",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        }

    def grid(*_args, **kwargs):
        captured["grid_identity"] = kwargs["vision_identity"]
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_doubao_text", combined)
    monkeypatch.setattr(service, "_generate_grid_images", grid)
    settings = {**_settings(), "identity_override_draft_ids": [7]}

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["vision_identity"]["status"] == "user_override"
    assert result["result"]["vision_identity"]["confidence"] == "low"
    assert captured["identity"] == result["result"]["vision_identity"]
    assert captured["grid_identity"] == result["result"]["vision_identity"]


@pytest.mark.parametrize(
    ("error", "expected_vision_status_class"),
    [
        (
            DoubaoVisionError(
                "temporary",
                error_kind="transient",
                retryable=True,
            ),
            "transient",
        ),
        (
            DoubaoVisionError(
                "missing key",
                error_kind="configuration",
                retryable=False,
            ),
            "configuration",
        ),
        (
            DoubaoVisionError(
                "invalid subject JSON",
                error_kind="invalid_response",
                retryable=False,
            ),
            "invalid_response",
        ),
    ],
)
def test_doubao_failure_falls_back_to_source_title_and_still_runs_text(
    monkeypatch, error, expected_vision_status_class: str
) -> None:
    """视觉主体识别失败不再硬拦截：改用源标题兜底，继续文案与生图并正常完成。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(error),
    )
    calls = {"text": 0, "grid": 0}

    def combined(*_args, **_kwargs):
        calls["text"] += 1
        return {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "travel mug",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        }

    def grid(*_args, **_kwargs):
        calls["grid"] += 1
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_doubao_text", combined)
    monkeypatch.setattr(service, "_generate_grid_images", grid)

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "completed"
    notes = result["result"]["ai_notes"]
    assert "subject_identity:source-title-fallback" in notes
    assert f"subject_identity:vision-fallback:{error.error_kind}" in notes
    assert result["result"]["vision_identity"]["status"] == "accepted"
    assert (
        result["result"]["provider_status_classes"]["doubao_vision"]
        == expected_vision_status_class
    )
    assert result["result"]["text_generation"]["status"] == "success"
    assert calls == {"text": 1, "grid": 1}


def test_doubao_retry_exhaustion_still_falls_back_and_reports_attempts(
    monkeypatch,
) -> None:
    """视觉重试耗尽也改用源标题兜底继续，但已消耗的重试次数仍如实上报。"""
    service = _process_service(monkeypatch)
    error = DoubaoVisionError(
        "temporary",
        error_kind="transient",
        retryable=True,
        attempt_count=2,
    )
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(error),
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *_args, **_kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    # 识别失败不在批次层面判失败（尽量放行），但仍如实记录底层重试次数。
    assert result["status"] == "completed"
    assert result["result"]["provider_attempts"]["doubao_vision"] == 2
    assert "subject_identity:source-title-fallback" in result["result"]["ai_notes"]


def test_doubao_identity_receipt_avoids_repeat_recognition_on_task_retry(monkeypatch) -> None:
    service = _process_service(monkeypatch)

    class ReceiptRepository:
        def __init__(self) -> None:
            self.receipts: dict[str, dict] = {}

        @staticmethod
        def prompts() -> dict[str, str]:
            return {}

        @staticmethod
        def active_prompt_template() -> None:
            return None

        def load_stage_receipt(self, _task_id, _item_id, stage, **_kwargs):
            return self.receipts.get(stage)

        def upsert_stage_receipt(
            self, _task_id, _item_id, stage, *, input_hash, output_data, **_kwargs
        ):
            receipt = {"input_hash": input_hash, "output": output_data}
            self.receipts[stage] = receipt
            return receipt

        def delete_invalid_stage_receipt(
            self, _task_id, _item_id, stage, *, expected_input_hash, **_kwargs
        ):
            receipt = self.receipts.get(stage)
            if receipt and receipt["input_hash"] != expected_input_hash:
                self.receipts.pop(stage, None)
                return True
            return False

        def delete_downstream_stage_receipts(
            self, _task_id, _item_id, stages, **_kwargs
        ):
            for stage in stages:
                self.receipts.pop(stage, None)
            return 0

    service.repository = ReceiptRepository()
    recognition_calls = 0

    def recognize(*_args, **_kwargs) -> SubjectAnalysis:
        nonlocal recognition_calls
        recognition_calls += 1
        return SubjectAnalysis(
            sellable_subject="travel mug",
            subject_explanation="The foreground travel mug is the complete product.",
            visible_attributes=("cylindrical body",),
            excluded_elements=("table",),
            confidence="high",
            uncertainty_reason="",
        )

    monkeypatch.setattr(service, "_recognize_doubao_subject", recognize)
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "product_dimensions": {},
        },
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
            attempt_count=1,
            provider_status_class="success",
        ),
    )

    first = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )
    assert "images" in service.repository.receipts
    second = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )

    assert first["status"] == second["status"] == "completed"
    assert recognition_calls == 1
    assert second["result"]["provider_attempts"]["doubao_vision"] == 0
    assert second["result"]["provider_status_classes"]["doubao_vision"] == "receipt_hit"


@pytest.mark.parametrize("review_values", [[], ["  定制纹样  ", "", " "]])
def test_text_receipt_retains_combined_metadata_and_review_on_reuse(monkeypatch, review_values) -> None:
    service = _process_service(monkeypatch)
    service.repository = _ReceiptRepository()
    text_calls = 0
    translations = {"蓝色": "Blue", "红色": "Red", "定制纹样": "定制纹样"}
    generated = {
        "title": "  Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup  ",
        "description": VALID_DESCRIPTION,
        "variant_translations": translations,
        "variant_translation_review_values": review_values,
        "variant_translation_sources": {"ai": "1", "builtin": "1", "original": len(review_values) > 0, "other": 3},
        "vision_subject": "wrong generated subject",
        "vision_preliminary_title": "Travel Mug",
        "product_dimensions": {},
    }

    def generate_text(*_args, **_kwargs):
        nonlocal text_calls
        text_calls += 1
        service._attempt_state().doubao_text = 1
        return generated

    monkeypatch.setattr(service, "_generate_doubao_text", generate_text)
    monkeypatch.setattr(service, "_generate_grid_images", lambda *_, **__: GridImageOutput(
        carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
        attempt_count=1, provider_status_class="success",
    ))
    draft = {**_draft(), "raw_payload": {
        **_raw(), "source_variant_records": [
            {"attributes": [{"name": "Color", "value": value}]}
            for value in translations
        ],
    }}
    item = {"id": 1, "item_id": 101}
    first = service._process_one(item, draft, _settings(), False, task_id=12)
    receipt = service.repository.receipts["doubao_text"]["output"]
    second = service._process_one(item, draft, _settings(), False, task_id=12)

    assert first["status"] == second["status"] == "completed"
    assert text_calls == 1
    expected_review = ["定制纹样"] if review_values else []
    expected_sources = {"ai": 1, "builtin": 1, "original": int(bool(review_values))}
    for result in (first["result"], second["result"]):
        assert result["variant_value_translations"] == translations
        assert result["variant_translation_review_values"] == expected_review
        assert result["variant_translation_sources"] == expected_sources
        assert ("variant_values:review-required:1" in result["ai_notes"]) == bool(review_values)
        assert "variant_values:managed-service" in result["ai_notes"]
        assert "variant_values:builtin:1" in result["ai_notes"]
    assert receipt["variant_translation_review_values"] == expected_review
    assert receipt["variant_translation_sources"] == expected_sources
    assert receipt["vision_preliminary_title"] == generated["vision_preliminary_title"]
    assert receipt["title"] == first["result"]["optimized_title"] == generated["title"].strip()
    assert receipt["vision_subject"] == "travel mug"
    assert service.repository.receipts["doubao_text"]["output"] == receipt
    assert first["result"]["provider_attempts"]["doubao_text"] == 1
    assert first["result"]["provider_status_classes"]["doubao_text"] == "success"
    assert "text" not in first["result"]["billing_skipped_kinds"]
    assert second["result"]["provider_attempts"]["doubao_text"] == 0
    assert second["result"]["provider_status_classes"]["doubao_text"] == "receipt_hit"
    assert second["result"]["text_generation"]["status"] == "receipt_hit"
    assert "structured_text:receipt-hit" in second["result"]["ai_notes"]
    assert second["result"]["billing_skipped_kinds"] == ["text"]


def test_new_task_reuses_exact_vision_and_text_without_billing_text_again(
    monkeypatch,
) -> None:
    service = _process_service(monkeypatch)
    service.repository = _PersistentCacheRepository()
    recognition_calls = 0
    text_calls = 0

    def recognize(*_args, **_kwargs) -> SubjectAnalysis:
        nonlocal recognition_calls
        recognition_calls += 1
        state = service._attempt_state()
        state.doubao_vision = 1 if recognition_calls == 1 else 0
        state.doubao_vision_cache_hit = recognition_calls > 1
        return SubjectAnalysis(
            sellable_subject="travel mug",
            subject_explanation="The travel mug is the complete foreground product.",
            visible_attributes=("blue body",),
            excluded_elements=("table",),
            confidence="high",
            uncertainty_reason="",
        )

    def generate_text(*_args, **_kwargs):
        nonlocal text_calls
        text_calls += 1
        service._attempt_state().doubao_text = 1
        return {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "travel mug",
            "product_dimensions": {},
        }

    monkeypatch.setattr(service, "_recognize_doubao_subject", recognize)
    monkeypatch.setattr(service, "_generate_doubao_text", generate_text)
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )

    first = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )
    second = service._process_one(
        {"id": 2, "item_id": 201}, _draft(), _settings(), False, task_id=13
    )
    changed_site = service._process_one(
        {"id": 3, "item_id": 301},
        _draft(),
        {**_settings(), "target_site": "CA"},
        False,
        task_id=14,
    )

    assert first["status"] == second["status"] == changed_site["status"] == "completed"
    assert recognition_calls == 3
    assert text_calls == 2
    assert second["result"]["provider_status_classes"]["doubao_vision"] == "cache_hit"
    assert second["result"]["provider_status_classes"]["doubao_text"] == "cache_hit"
    assert second["result"]["billing_skipped_kinds"] == ["text"]
    assert changed_site["result"]["provider_status_classes"]["doubao_text"] == "success"


def test_operator_title_change_invalidates_doubao_identity_receipt(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    service.repository = _ReceiptRepository()
    recognition_titles: list[str] = []

    def recognize(_image_url: str, source_title: str) -> SubjectAnalysis:
        recognition_titles.append(source_title)
        return SubjectAnalysis(
            sellable_subject="travel mug",
            subject_explanation="The foreground travel mug is the complete product.",
            visible_attributes=("cylindrical body",),
            excluded_elements=("table",),
            confidence="high",
            uncertainty_reason="",
        )

    monkeypatch.setattr(service, "_recognize_doubao_subject", recognize)
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )

    first_draft = {
        **_draft(),
        "title": "用户修正的中文水杯标题",
        "raw_payload": {**_raw(), "source_title": "1688 ORIGINAL MUG TITLE"},
    }
    second_draft = {
        **_draft(),
        "title": "用户再次修正的中文保温杯标题",
        "raw_payload": {**_raw(), "source_title": "1688 ORIGINAL MUG TITLE"},
    }
    first = service._process_one(
        {"id": 1, "item_id": 101}, first_draft, _settings(), False, task_id=12
    )
    second = service._process_one(
        {"id": 1, "item_id": 101}, second_draft, _settings(), False, task_id=12
    )

    assert first["status"] == second["status"] == "completed"
    assert recognition_titles == [
        first_draft["title"],
        second_draft["title"],
    ]
    assert second["result"]["provider_attempts"]["doubao_vision"] == 1


def test_source_title_is_part_of_in_memory_doubao_subject_cache(monkeypatch) -> None:
    service = object.__new__(ProductProcessingService)
    service._doubao_subject_cache = {}
    service._doubao_subject_cache_lock = threading.Lock()
    calls: list[str] = []

    class Client:
        last_attempt_count = 1

        def recognize_subject(
            self, _image_data_url: str, source_title: str
        ) -> SubjectAnalysis:
            calls.append(source_title)
            return SubjectAnalysis(
                sellable_subject="mahjong tile set",
                subject_explanation="The foreground tiles are the sellable product.",
                visible_attributes=("ivory-colored tiles",),
                excluded_elements=("table cloth",),
                confidence="high",
                uncertainty_reason="",
            )

    monkeypatch.setattr(
        service,
        "_image_to_data_url",
        lambda _url: "data:image/jpeg;base64,dGVzdA==",
    )
    monkeypatch.setattr(service, "_doubao_vision_client", Client)

    first = service._recognize_doubao_subject(
        "https://example.com/mahjong.jpg", "象牙色家用麻将牌"
    )
    repeated = service._recognize_doubao_subject(
        "https://example.com/mahjong.jpg", "象牙色家用麻将牌"
    )
    changed = service._recognize_doubao_subject(
        "https://example.com/mahjong.jpg", "象牙色家用麻将套装"
    )

    assert first == repeated == changed
    assert calls == ["象牙色家用麻将牌", "象牙色家用麻将套装"]
    assert service._attempt_state().doubao_vision == 1


def test_retry_reuses_successful_images_and_only_retries_failed_doubao_text(monkeypatch) -> None:
    service = _process_service(monkeypatch)

    class ReceiptRepository:
        def __init__(self) -> None:
            self.receipts: dict[str, dict] = {}

        @staticmethod
        def prompts() -> dict[str, str]:
            return {}

        @staticmethod
        def active_prompt_template() -> None:
            return None

        def load_stage_receipt(self, _task_id, _item_id, stage, **_kwargs):
            return self.receipts.get(stage)

        def upsert_stage_receipt(
            self, _task_id, _item_id, stage, *, input_hash, output_data, **_kwargs
        ):
            receipt = {"input_hash": input_hash, "output": output_data}
            self.receipts[stage] = receipt
            return receipt

        def delete_invalid_stage_receipt(
            self, _task_id, _item_id, stage, *, expected_input_hash, **_kwargs
        ):
            receipt = self.receipts.get(stage)
            if receipt and receipt["input_hash"] != expected_input_hash:
                self.receipts.pop(stage, None)
                return True
            return False

        def delete_downstream_stage_receipts(
            self, _task_id, _item_id, stages, **_kwargs
        ):
            for stage in stages:
                self.receipts.pop(stage, None)
            return 0

    service.repository = ReceiptRepository()
    text_calls = 0
    grid_calls = 0

    def text(*args, **kwargs):
        nonlocal text_calls
        text_calls += 1
        if text_calls == 1:
            raise DoubaoTextError(
                "temporary text failure",
                error_kind="transient",
                retryable=True,
                attempt_count=3,
            )
        return {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "vision_subject": "travel mug",
            "vision_preliminary_title": "",
            "product_dimensions": {},
        }

    def grid(*args, **kwargs):
        nonlocal grid_calls
        grid_calls += 1
        return GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            summary_url="https://example.com/grid-summary.jpg",
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_doubao_text", text)
    monkeypatch.setattr(service, "_generate_grid_images", grid)

    first = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )
    assert "images" in service.repository.receipts
    first_image_hash = service.repository.receipts["images"]["input_hash"]
    second = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )

    assert first["status"] == "attention_required"
    assert second["status"] == "completed"
    assert text_calls == 2
    assert service.repository.receipts["images"]["input_hash"] == first_image_hash
    assert grid_calls == 1
    assert second["result"]["provider_attempts"]["four_grid"] == 0
    assert second["result"]["provider_status_classes"]["four_grid"] == "receipt_hit"


def _draft() -> dict:
    return {
        "id": 7,
        "status": "processing",
        "title": "500 ml Stainless Steel Travel Mug",
        "image_url": "https://example.com/source.jpg",
        "raw_payload": _raw(),
    }


def _settings() -> dict:
    return {
        "processing_scope": ["title", "details", "four_grid"],
        "title_optimize": True,
        "ai_media_opt_in": True,
        "image_template": "B",
        "target_language": "en",
        "target_site": "US",
    }


@pytest.fixture
def _marketing_process(monkeypatch):
    from wh_local.modules.product_processing.domain.image_budget import ImageBudget

    service = _process_service(monkeypatch)
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)

    class PreviewImages:
        @staticmethod
        def review_status_for_preview_url(value, _workspace_id):
            return "qc_failed" if "rejected" in value else "approved"

        @staticmethod
        def media_asset_id_for_preview_url(_value, _workspace_id):
            return ""

    service.preview_images = PreviewImages()
    # 任务控制：_process_one 现在用 _raise_if_task_stopped 判断暂停/取消，
    # 替身里由各用例通过 stop_reason 控制（None 表示任务正常）。
    stop = {"reason": ""}
    service.stop_reason = stop

    def raise_if_stopped(*_args, **_kwargs):
        if stop["reason"]:
            raise service_module._TaskControlStopped(stop["reason"])

    service._raise_if_task_stopped = raise_if_stopped

    def reject_network(*_args, **_kwargs):
        pytest.fail("营销降级测试不得访问网络或真实模型")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    completion = {
        "requested": ["feature_cards", "material_macro"],
        "completed": ["feature_cards"],
        "skipped": {"material_macro": "resolution-insufficient"},
        "material": {"status": "skipped", "reason": "resolution-insufficient"},
        "warnings": ["材质素材不足，已跳过材质版式，其余图片正常保留"],
    }
    marketing_paths = ["/tmp/marketing-feature.jpg", "/tmp/marketing-white.jpg"]

    def marketing(*_args, **kwargs):
        kwargs["completion_out"].update(completion)
        kwargs["locked_reference_out"].append("/tmp/marketing-reference.jpg")
        budget = ImageBudget()
        budget.protect("auto-detail", 2)
        budget.protect("auto-person", 2)
        kwargs["candidate_context_out"].update(
            enabled=bool(marketing_paths) and kwargs["mode"] != "set",
            image_budget=budget, ai_notes=kwargs["ai_notes"], task_id=_args[0],
            workspace_id=kwargs["workspace_id"], selected=[], candidates={}, winners={},
        )
        return list(marketing_paths), marketing_paths[-1] if marketing_paths else ""

    monkeypatch.setattr(service, "_generate_marketing_images", marketing)
    monkeypatch.setattr(
        service,
        "_generate_detail_photo",
        lambda *_args, **_kwargs: (["/tmp/marketing-detail.jpg"], True),
    )
    monkeypatch.setattr(
        service,
        "_generate_person_usage_photo",
        lambda *_args, **_kwargs: (["/tmp/marketing-person.jpg"], True),
    )
    monkeypatch.setattr(service, "_generate_grid_images", reject_network)
    return service, completion, marketing_paths


def test_process_marketing_subject_recognition_uses_marketing_vision_model(
    monkeypatch, _marketing_process,
) -> None:
    from wh_local.modules.product_processing.doubao_ark import (
        MARKETING_VISION_MODEL_ID,
    )

    service, completion, _paths = _marketing_process
    captured: dict[str, object] = {}

    def recognize(_urls, _title, **kwargs):
        captured.update(kwargs)
        return SubjectAnalysis(
            sellable_subject="travel mug",
            subject_explanation="The travel mug is the complete foreground sellable product.",
            visible_attributes=("cylindrical body",),
            excluded_elements=("background",),
            confidence="high",
            uncertainty_reason="",
        )

    monkeypatch.setattr(service, "_recognize_doubao_subject", recognize)
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert captured == {"vision_model_id": MARKETING_VISION_MODEL_ID}
    assert result["result"]["vision_identity"]["model"] == MARKETING_VISION_MODEL_ID


@pytest.mark.parametrize("reason", ["用户已暂停任务", "用户已取消任务"])
def test_process_marketing_propagates_task_control(monkeypatch, _marketing_process, reason) -> None:
    service, completion, _paths = _marketing_process
    # 暂停/取消由任务控制统一拦截：生图阶段在真正发起生图前先检查任务状态。
    service.stop_reason["reason"] = reason

    def stop_generation(*_args, **_kwargs):
        pytest.fail("任务已暂停/取消，不应再发起营销生图")

    monkeypatch.setattr(service, "_generate_marketing_images", stop_generation)
    with pytest.raises(service_module._TaskControlStopped) as caught:
        service._process_one(
            {"id": 1}, _draft(),
            {**_settings(), "marketing_images": True, "marketing_templates": completion["requested"]},
            False, task_id=12,
        )
    assert caught.value.reason == reason


@pytest.mark.parametrize("reason", ["resolution-insufficient", "no-visible-evidence"])
def test_process_marketing_material_skip_completes_with_other_images(
    _marketing_process, reason,
) -> None:
    service, completion, marketing_paths = _marketing_process
    completion["material"]["reason"] = reason
    completion["skipped"]["material_macro"] = reason
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "completed"
    payload = result["result"]
    integrity = payload["media_integrity"]
    assert integrity["ok"] is True
    assert integrity["blockers"] == []
    assert integrity["marketing"]["auto_detail"] is True
    assert integrity["marketing"]["auto_detail_approved_count"] == 1
    assert integrity["marketing"]["auto_person"] is True
    assert payload["carousel_image_paths"] == [
        marketing_paths[0], "/tmp/marketing-detail.jpg", marketing_paths[1],
    ]
    assert payload["detail_image_paths"] == [
        "/tmp/marketing-person.jpg", "/tmp/marketing-detail.jpg",
    ]
    assert "marketing:result:1/1" in payload["ai_notes"]
    assert not any(note.startswith("marketing:incomplete:") for note in payload["ai_notes"])


@pytest.mark.parametrize("reason", ["resolution-insufficient", "no-visible-evidence"])
def test_process_marketing_material_skip_keeps_other_template_failure_retryable(
    _marketing_process, reason,
) -> None:
    service, completion, marketing_paths = _marketing_process
    completion["requested"].append("scene_hero")
    completion["material"]["reason"] = reason
    completion["skipped"]["material_macro"] = reason
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    from wh_local.modules.product_processing.preview_image_service import PreviewImageService

    draft = _draft()
    draft["raw_payload"]["source_url"] = "https://example.com/original-product"
    result = service._process_one({"id": 1}, draft, settings, False, task_id=12)

    assert result["status"] == "attention_required"
    payload = result["result"]
    assert payload["source_url"] == "https://example.com/original-product"
    assert payload["carousel_image_paths"] == [
        marketing_paths[0], "/tmp/marketing-detail.jpg", marketing_paths[1],
    ]
    assert payload["media_integrity"]["blockers"] == ["精选版式未齐：scene_hero"]
    marketing = payload["media_integrity"]["marketing"]
    assert marketing["auto_detail"] is True
    assert marketing["auto_person"] is True
    assert payload["failure_class"] == "technical_retryable"
    assert payload["retryable"] is True
    # 部分版式失败但已有成功版式且详情/人物图齐全：允许预检导出已成功版式
    assert PreviewImageService.lazy_export_readiness(payload)["exportable"] is True


@pytest.mark.parametrize("reason", ["resolution-insufficient", "no-visible-evidence"])
def test_process_marketing_all_templates_skipped_without_output_blocks_completion(
    _marketing_process, reason,
) -> None:
    service, completion, marketing_paths = _marketing_process
    completion["requested"] = ["material_macro"]
    completion["completed"] = []
    completion["material"]["reason"] = reason
    completion["skipped"]["material_macro"] = reason
    marketing_paths.clear()
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "attention_required"
    payload = result["result"]
    assert payload["media_integrity"]["ok"] is False
    assert payload["media_integrity"]["blockers"] == [
        "精选营销图未生成；费用请以本轮处理模式与账户结算记录为准",
    ]
    assert payload["carousel_image_paths"] == []
    assert payload["detail_image_paths"] == []
    assert "marketing:result:0/0" in payload["ai_notes"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [("failed", "resolution-insufficient"), ("failed", "qc_failed"), ("skipped", "qc_failed")],
)
def test_process_marketing_material_qc_failure_is_not_exempted(
    _marketing_process, status, reason,
) -> None:
    service, completion, marketing_paths = _marketing_process
    completion["material"] = {"status": status, "reason": reason}
    completion["skipped"]["material_macro"] = reason
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "attention_required"
    payload = result["result"]
    assert payload["media_integrity"]["blockers"] == ["精选版式未齐：material_macro"]
    assert marketing_paths[0] in payload["carousel_image_paths"]
    assert payload["media_integrity"]["marketing"]["auto_detail"] is True
    assert payload["media_integrity"]["marketing"]["auto_person"] is True


@pytest.mark.parametrize(
    ("method", "field", "blocker"),
    [
        ("_generate_detail_photo", "auto_detail", "精选普通详情图未生成"),
        ("_generate_person_usage_photo", "auto_person", "精选人物使用图未生成"),
    ],
)
@pytest.mark.parametrize("failure", ["empty", "qc_failed", "not_ai"])
def test_process_marketing_material_skip_does_not_exempt_auto_image_failure(
    monkeypatch, _marketing_process, method, field, blocker, failure,
) -> None:
    service, completion, marketing_paths = _marketing_process
    candidate = "/tmp/marketing-rejected.jpg"
    output = {
        "empty": ([], False),
        "qc_failed": ([candidate], True),
        "not_ai": (["/tmp/marketing-fallback.jpg"], False),
    }[failure]
    monkeypatch.setattr(service, method, lambda *_args, **_kwargs: output)
    settings = {
        **_settings(),
        "marketing_images": True,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "attention_required"
    payload = result["result"]
    assert payload["failure_class"] == "technical_retryable"
    assert payload["error_type"] == "marketing_images_incomplete"
    assert payload["retryable"] is True
    assert blocker in payload["media_integrity"]["blockers"]
    assert payload["media_integrity"]["marketing"][field] is False
    assert marketing_paths[0] in payload["carousel_image_paths"]
    assert "marketing:result:1/1" in payload["ai_notes"]
    assert payload["media_integrity"]["marketing"][
        "auto_person" if field == "auto_detail" else "auto_detail"
    ] is True
    assert all(value not in payload["carousel_image_paths"] for value in output[0])
    assert set(output[0]) <= set(payload["detail_image_paths"])
    if field == "auto_detail":
        assert payload["media_integrity"]["marketing"]["auto_detail_approved_count"] == 0


@pytest.mark.parametrize(
    ("mode", "context_state"),
    [("single", "missing"), ("single", "disabled"), ("single", "failed"),
     ("set", "missing"), ("set", "disabled")],
)
def test_process_marketing_missing_repair_context_keeps_single_image_gate(
    monkeypatch, _marketing_process, mode, context_state,
) -> None:
    service, completion, marketing_paths = _marketing_process
    generate = service._generate_marketing_images

    def marketing(*args, **kwargs):
        output = generate(*args, **kwargs)
        kwargs["candidate_context_out"].clear()
        if context_state == "disabled":
            kwargs["candidate_context_out"]["enabled"] = False
        if context_state == "failed":
            raise RuntimeError("营销版式已保存，候选修复上下文创建失败")
        return output

    def unexpected_generation(*_args, **_kwargs):
        pytest.fail("缺少候选上下文时不能直接发起额外生图")

    def unexpected_local_detail(*_args, **_kwargs):
        pytest.fail("精选模式不画本地详情图")

    monkeypatch.setattr(service, "_generate_local_detail_images", unexpected_local_detail, raising=False)
    monkeypatch.setattr(service, "_generate_detail_images_local", unexpected_local_detail)
    monkeypatch.setattr(service, "_generate_marketing_images", marketing)
    monkeypatch.setattr(service, "_generate_detail_photo", unexpected_generation)
    monkeypatch.setattr(service, "_generate_person_usage_photo", unexpected_generation)
    settings = {
        **_settings(), "marketing_images": True, "marketing_mode": mode,
        "marketing_templates": completion["requested"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    payload = result["result"]
    integrity = payload["media_integrity"]
    assert payload["carousel_image_paths"] == ([] if context_state == "failed" else marketing_paths)
    assert payload["detail_image_paths"] == []
    if context_state == "failed":
        # 候选修复上下文创建抛错：marketing 产物被丢弃，completion 只剩版式记录，
        # 不再记 auto_detail/auto_person 阻塞，整条链路判 completed。
        assert "auto_detail" not in integrity["marketing"]
        assert "auto_person" not in integrity["marketing"]
        assert result["status"] == "completed"
    elif mode == "single":
        # single 模式：缺候选修复上下文时 auto_detail/auto_person 记为「未生成」，
        # 无其它缺口时按阻塞判 attention_required。
        assert result["status"] == "attention_required"
        assert integrity["blockers"] == ["精选普通详情图未生成", "精选人物使用图未生成"]
        assert integrity["marketing"]["auto_detail"] is False
        assert integrity["marketing"]["auto_person"] is False
    else:
        assert result["status"] == "completed"
        assert integrity["blockers"] == []
        assert "auto_detail" not in integrity["marketing"]
        assert "auto_person" not in integrity["marketing"]


def test_explicit_image_weight_reaches_final_dimensions_and_beats_ai_estimate(
    monkeypatch,
) -> None:
    service = _process_service(monkeypatch)
    captured: dict[str, object] = {}
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(
        service,
        "_recognize_doubao_subject",
        lambda *_args, **_kwargs: SubjectAnalysis(
            sellable_subject="resin pumpkin figurine",
            subject_explanation="The figurine is the complete sellable product.",
            visible_attributes=("orange resin pumpkin",),
            excluded_elements=("background",),
            confidence="high",
            uncertainty_reason="",
            explicit_measurements={"weight_g": 320.0},
        ),
    )

    def combined(*_args, **kwargs):
        captured["known_dimensions"] = kwargs["known_dimensions"]
        return {
            "title": "",
            "description": "",
            "variant_translations": {},
            "product_dimensions": {
                "length_cm": 10,
                "width_cm": 8,
                "height_cm": 12,
                "weight_g": 50,
            },
        }

    monkeypatch.setattr(service, "_generate_doubao_text", combined)
    settings = {
        **_settings(),
        "processing_scope": ["product_dimensions"],
        "ai_media_opt_in": False,
    }

    result = service._process_one(
        {"id": 1},
        _draft(),
        settings,
        False,
        task_id=12,
    )

    assert result["status"] == "completed"
    assert captured["known_dimensions"] == {"weight_g": 320.0}
    assert result["result"]["product_dimensions"]["weight_g"] == 320.0


def test_process_success_exposes_five_points_grid_attempts_and_stage_timings(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
        },
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
            summary_url="https://example.com/grid-summary.jpg",
            attempt_count=1,
            provider_status_class="success",
            stage_timings_ms={
                "grid_generation_ms": 12,
                "grid_validation_ms": 3,
                "publish_ms": 2,
            },
        ),
    )

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["description"].count("\n") == 4
    assert len(result["result"]["carousel_image_paths"]) == 4
    assert result["result"]["provider_attempts"] == {
        "doubao_vision": 1,
        "doubao_text": 1,
        "four_grid": 1,
    }
    assert result["result"]["provider_status_classes"]["four_grid"] == "success"
    assert result["result"]["stage_timings_ms"]["grid_generation_ms"] == 12
    assert result["result"]["stage_timings_ms"]["total_processing_ms"] >= 0


def test_image_only_scope_does_not_validate_or_generate_listing_text(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    draft = _draft()
    draft["title"] = "不锈钢保温杯"
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: pytest.fail("image-only scope must not call text"),
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )
    settings = {**_settings(), "processing_scope": ["four_grid"]}

    result = service._process_one({"id": 1}, draft, settings, False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["optimized_title"] == "不锈钢保温杯"
    assert result["result"]["text_generation"]["status"] == "not_requested"


def test_deterministic_dimensions_remain_instance_callable() -> None:
    service = object.__new__(ProductProcessingService)

    result = service._extract_deterministic_size(
        {"source_attributes": {"包装尺寸": "15*10*4cm", "重量": "180g"}}
    )

    assert result is not None
    assert result["length_cm"] == 15
    assert result["width_cm"] == 10
    assert result["height_cm"] == 4
    assert result["weight_g"] == 180


@pytest.mark.parametrize(
    ("raw", "expected_weight_g"),
    [
        ({"source_attributes": [{"attribute_name_en": "Weight", "value_name_en": "275g"}], "weight_text": "50g"}, 275),
        ({"employee_action_weight_kg": 0.32, "weight_text": "50g"}, 320),
        ({"source_variant_records": [{"selected": False, "weight_text": "800g"}, {"selected": True, "weight_text": "300g"}], "weight_text": "50g"}, 300),
    ],
)
def test_explicit_table_or_selected_sku_weight_beats_generic_weight(
    raw: dict, expected_weight_g: float
) -> None:
    service = object.__new__(ProductProcessingService)

    result = service._extract_deterministic_size(raw)

    assert result is not None
    assert result["weight_g"] == expected_weight_g


def test_detail_generation_keeps_original_main_before_1688_detail_images(
    monkeypatch,
) -> None:
    service = _process_service(monkeypatch)
    captured: dict[str, list[str]] = {}
    draft = _draft()
    draft["raw_payload"] = {
        **draft["raw_payload"],
        "source_detail_image_urls": ["https://example.com/detail-source.jpg"],
    }
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
            "product_dimensions": {},
        },
    )
    def detail(*args, **_kwargs):
        captured["references"] = args[2]
        return (["https://example.com/generated-detail.jpg"], True)

    monkeypatch.setattr(service, "_generate_detail_photo", detail)
    settings = {
        **_settings(),
        "processing_scope": ["title", "details", "detail_images"],
    }

    result = service._process_one({"id": 1}, draft, settings, False, task_id=12)

    assert result["status"] == "completed"
    assert captured["references"] == [
        "https://example.com/source.jpg",
        "https://example.com/detail-source.jpg",
    ]


def test_empty_detail_image_result_is_retryable_failure(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    monkeypatch.setattr(service, "_generate_detail_photo", lambda *args, **kwargs: ([], False))
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/g{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )
    settings = {
        **_settings(),
        "processing_scope": ["title", "details", "four_grid", "detail_images"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "attention_required"
    assert result["result"]["error_type"] == "detail_images_incomplete"
    assert result["result"]["retryable"] is True
    assert result["result"]["partial_result"] is True
    assert result["result"]["pending_stage"] == "detail_images"
    # 详情图缺失时仍要把已生成的轮播图带回结果，预检不能是空壳。
    assert len(result["result"]["carousel_image_paths"]) == 4
    assert result["result"]["media_integrity"]["blockers"] == ["详情图未生成"]


def test_images_receipt_hash_changes_with_real_image_prompt_key() -> None:
    service = object.__new__(ProductProcessingService)

    class _MutablePromptRepository:
        values = {"grid_image": "grid-v1"}

        @classmethod
        def prompts(cls):
            return dict(cls.values)

    service.repository = _MutablePromptRepository()
    first = service._processing_stage_input_hash("images", {"source": "same"})
    _MutablePromptRepository.values["grid_image"] = "grid-v2"
    second = service._processing_stage_input_hash("images", {"source": "same"})

    assert first != second


def test_branch_receipt_inputs_track_real_dependencies_without_cross_scope(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    service.repository = _ReceiptRepository()
    captured: dict[str, dict] = {}
    original_hash = service._processing_stage_input_hash

    def capture(stage, input_data):
        captured[stage] = input_data
        return original_hash(stage, input_data)

    monkeypatch.setattr(service, "_processing_stage_input_hash", capture)
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(
                f"https://example.com/grid-{index}.jpg" for index in range(4)
            ),
            attempt_count=1,
            provider_status_class="success",
        ),
    )
    draft = _draft()
    draft["raw_payload"] = {
        **draft["raw_payload"],
        "description": "Source description changes the real image prompt context.",
    }

    result = service._process_one(
        {"id": 1, "item_id": 101}, draft, _settings(), False, task_id=12
    )

    assert result["status"] == "completed"
    assert captured["doubao_text"]["scope"] == ["details", "title"]
    assert "four_grid" not in captured["doubao_text"]["scope"]
    assert (
        captured["images"]["source_facts"]["description"]
        == "Source description changes the real image prompt context."
    )


def test_grid_quality_failure_falls_back_to_source_images_and_blocks_completion(monkeypatch) -> None:
    """四宫格未凑满 4 张不得静默完成：保留源图供预检查看，但状态转待处理并阻断导出。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
        },
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            rejected_image_paths=("/tmp/provider-original.png",)
        ),  # 空轮播 + 原图留存 = 质量门/拆图失败
    )

    result = service._process_one({"id": 1}, _draft(), _settings(), False, task_id=12)

    assert result["status"] == "attention_required"
    assert result["result"]["text_generation"]["status"] == "success"
    # 轮播用源图兜底供预检查看，但完整性门明确阻断完成/导出。
    assert result["result"]["carousel_image_paths"] == ["https://example.com/source.jpg"]
    assert result["result"]["provider_status_classes"]["four_grid"] == "source_fallback"
    assert result["result"]["error_type"] == "carousel_images_incomplete"
    assert result["result"]["partial_result"] is True
    assert result["result"]["pending_stage"] == "four_grid"
    assert result["result"]["media_integrity"]["ok"] is False
    notes = result["result"]["ai_notes"]
    assert "grid:incomplete:blocked" in notes
    assert any(note.startswith("grid:missing:") for note in notes)
    assert result["result"]["optimized_title"].startswith(
        "Insulated Stainless Steel Travel Mug"
    )
    assert result["result"]["description"] == VALID_DESCRIPTION
    assert "force_import_acknowledged" not in "|".join(notes)


def test_image_failure_falls_back_and_preserves_successful_doubao_text_receipt(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    service.repository = _ReceiptRepository()
    def fail_grid(*args, **_kwargs):
        args[8].append(
            "image_set:ai-failed: reference image download failed: DNS lookup failed"
        )
        return GridImageOutput(
            carousel_urls=(),
            attempt_count=1,
            provider_status_class="gateway_unavailable",
        )

    monkeypatch.setattr(service, "_generate_grid_images", fail_grid)

    result = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )

    # 生图失败：状态转待处理，保留已成功的文案回执，且阻断导出。
    assert result["status"] == "attention_required"
    assert result["result"]["provider_status_classes"]["four_grid"] == "source_fallback"
    assert result["result"]["error_type"] == "carousel_images_incomplete"
    notes = result["result"]["ai_notes"]
    assert "grid:incomplete:blocked" in notes
    assert any(note.startswith("grid:fallback:") for note in notes)
    joined_notes = "|".join(notes)
    assert "image_set:ai-failed: reference image download failed: DNS lookup failed" in joined_notes
    assert "doubao_text" in service.repository.receipts
    assert service.repository.receipts["doubao_text"]["output"]["title"].startswith(
        "Insulated Stainless Steel Travel Mug"
    )


def test_provider_outage_media_failure_asks_to_retry_not_replace_link(monkeypatch) -> None:
    """上游生图维护/限流时，提示必须是「稍后重试」而不是「换链接」。"""
    service = _process_service(monkeypatch)

    def fail_grid(*args, **_kwargs):
        args[8].append(
            "image_set:ai-failed: primary:image_gpt attempt 1: provider submit failed: "
            "请求失败，该接口正在维护"
        )
        return GridImageOutput(
            carousel_urls=(),
            attempt_count=2,
            provider_status_class="gateway_unavailable",
        )

    monkeypatch.setattr(service, "_generate_grid_images", fail_grid)

    result = service._process_one(
        {"id": 1, "item_id": 101}, _draft(), _settings(), False, task_id=12
    )

    payload = result["result"]
    assert payload["error_type"] == "carousel_images_incomplete"
    assert payload["provider_status_classes"]["four_grid"] == "source_fallback"
    assert "AI 生图服务当前不可用" in payload["operator_hint"]
    assert "请更换链接" not in payload["operator_hint"]
    assert "上游原因" in payload["debug_hint"]
    assert "该接口正在维护" in payload["debug_hint"]


def test_source_fallback_grid_skips_detail_local_synthesis_and_ai(monkeypatch) -> None:
    """四宫格回退来源图时：详情图判为未产出，不得本地合成、不得记误导性 detail_images:ai。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_generate_detail_photo",
        lambda *args, **kwargs: pytest.fail("四宫格回退来源图时不得生成详情图"),
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            rejected_image_paths=("/tmp/provider-original.png",)
        ),
    )
    settings = {
        **_settings(),
        "processing_scope": ["title", "details", "four_grid", "detail_images"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "attention_required"
    assert result["result"]["provider_status_classes"]["four_grid"] == "source_fallback"
    assert result["result"]["error_type"] == "carousel_images_incomplete"
    assert result["result"]["pending_stage"] == "four_grid"
    notes = result["result"]["ai_notes"]
    assert "grid:incomplete:blocked" in notes
    assert "detail_images:skipped:grid_not_ai" in notes
    assert "detail_images:ai" not in notes
    assert "detail_images:local_synthesis" not in notes
    # 客户可读失败原因统一为链接级话术；原始技术原因保留在可展开的 debug_hint 里供运营排障。
    assert result["reason"] == policy_module.FAILED_LINK_OPERATOR_HINT
    assert "来源图兜底" in result["result"]["debug_hint"]


def test_ai_detail_success_appends_detail_ai_note(monkeypatch) -> None:
    """真走 AI 详情图并成功时才追加 detail_images:ai。"""
    service = _process_service(monkeypatch)
    monkeypatch.setattr(
        service,
        "_generate_detail_photo",
        lambda *args, **kwargs: (["https://example.com/generated-detail.jpg"], True),
    )
    monkeypatch.setattr(
        service,
        "_generate_grid_images",
        lambda *args, **kwargs: GridImageOutput(
            carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
            attempt_count=1,
            provider_status_class="success",
        ),
    )
    settings = {
        **_settings(),
        "processing_scope": ["title", "details", "four_grid", "detail_images"],
    }

    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert result["status"] == "completed"
    assert result["result"]["detail_image_paths"] == [
        "https://example.com/generated-detail.jpg"
    ]
    assert "detail_images:ai" in result["result"]["ai_notes"]


def test_detail_photo_keeps_both_rejected_candidates_with_qc_flag(monkeypatch) -> None:
    """质检两次不过：两张候选都保留并打 qc_failed 标记（红字提醒），不再实拍兜底。

    用户口径（2026-12-04）：质检可能误判，两次不过两张都放上去交人工复核；
    旧「实拍大图兜底」曾把 1688 广告长图顶进轮播（太抽象），已删除。
    """
    from types import SimpleNamespace

    service = object.__new__(ProductProcessingService)
    notes: list[str] = []
    monkeypatch.setattr(service_module, "_media_types", lambda: (object, RuntimeError, ValueError))
    monkeypatch.setattr(service_module, "detect_chinese_text", lambda _content: None)
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_note_content_reference", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service, "_apply_user_image_additions", lambda prompt, _key: prompt
    )
    monkeypatch.setattr(
        service, "_apply_batch_image_guidelines", lambda prompt, *_args, **_kwargs: prompt
    )
    monkeypatch.setattr(
        service, "_local_source_bytes", lambda value: value if isinstance(value, bytes) else None
    )
    monkeypatch.setattr(service, "_detail_photo_ok", lambda *args, **kwargs: False)
    persisted: list = []
    monkeypatch.setattr(
        service,
        "_persist_media_for_preview",
        lambda parts, *_args, **_kwargs: (
            persisted.extend(parts) or [f"https://example.com/detail-{index}.jpg" for index in range(len(parts))]
        ),
    )
    monkeypatch.setattr(
        service_module,
        "DoubaoArkClient",
        lambda *args, **kwargs: SimpleNamespace(
            complete=lambda *args, **kwargs: "A cap on a cafe table."
        ),
    )
    captured: list = []

    def _generate(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(content=b"x" * 2048, model="m")

    monkeypatch.setattr(
        service, "_media_processor", lambda: SimpleNamespace(generate=_generate)
    )

    paths, via_ai = service._generate_detail_photo(
        12,
        7,
        [b"x" * 4096],
        title="Cap",
        description="solid black fabric",
        category="apparel",
        ai_notes=notes,
    )

    assert len(captured) == 2  # 质检不过补生成一次后保留两张候选
    assert len(paths) == 2 and len(persisted) == 2, "两次不过两张候选都放上去"
    assert all(getattr(item, "review_status", "") == "qc_failed" for item in persisted)
    assert all(getattr(item, "review_reason", "") for item in persisted)
    assert via_ai is True, "保留的候选是 AI 生成，如实记 ai"
    assert "detail_images:qc-failed-kept:2" in notes
    assert not any(note.startswith("detail_images:photo-fallback") for note in notes)


def test_person_usage_photo_uses_vision_scene_and_persists(monkeypatch) -> None:
    """人物使用图：用视觉 usage_scene 构造提示词，质检通过后登记为详情图。"""
    from types import SimpleNamespace

    service = object.__new__(ProductProcessingService)
    notes: list[str] = []
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_note_content_reference", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service, "_apply_user_image_additions", lambda prompt, _key: prompt
    )
    monkeypatch.setattr(
        service, "_apply_batch_image_guidelines", lambda prompt, *_args, **_kwargs: prompt
    )
    monkeypatch.setattr(
        service,
        "_detail_photo_sources",
        lambda _values, _workspace_id: [
            ("data:image/jpeg;base64,AAAA", b"x" * 4096)
        ],
    )
    monkeypatch.setattr(service, "_detail_photo_ok", lambda *args, **kwargs: True)
    captured: list[str] = []

    def _generate(**kwargs):
        captured.append(str(kwargs.get("prompt") or ""))
        return SimpleNamespace(content=b"x" * 2048, model="m")

    monkeypatch.setattr(
        service, "_media_processor", lambda: SimpleNamespace(generate=_generate)
    )
    persisted: list = []
    monkeypatch.setattr(
        service,
        "_persist_media_for_preview",
        lambda parts, *_args, **_kwargs: (
            persisted.extend(parts) or ["https://example.com/person-usage.jpg"]
        ),
    )

    paths, via_ai = service._generate_person_usage_photo(
        12,
        7,
        ["https://example.com/source.jpg"],
        title="Wire Rope Cutter",
        category="hand_tools",
        vision_identity={
            "usage_scene": {
                "place": "a workshop bench",
                "action": "cutting a steel wire rope",
                "on_person": "both gloved hands",
            }
        },
        ai_notes=notes,
    )

    assert paths == ["https://example.com/person-usage.jpg"]
    assert via_ai is True and len(persisted) == 1
    assert "a workshop bench" in captured[0]
    assert "cutting a steel wire rope" in captured[0]
    assert "A visible face is allowed" in captured[0]
    assert "never a visible face" not in captured[0]
    assert "Black American woman" in captured[0] or "White American woman" in captured[0]
    assert "Absolutely no added text" in captured[0]


def test_person_usage_photo_skips_when_image_budget_exhausted(monkeypatch) -> None:
    """共享配额用完时人物使用图直接跳过，不再发起付费生图。"""
    from types import SimpleNamespace

    from wh_local.modules.product_processing.domain import image_budget as budget_module

    service = object.__new__(ProductProcessingService)
    notes: list[str] = []
    monkeypatch.setattr(service, "_raise_if_task_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_note_content_reference", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service, "_apply_user_image_additions", lambda prompt, _key: prompt
    )
    monkeypatch.setattr(
        service, "_apply_batch_image_guidelines", lambda prompt, *_args, **_kwargs: prompt
    )
    monkeypatch.setattr(
        service,
        "_detail_photo_sources",
        lambda _values, _workspace_id: [
            ("data:image/jpeg;base64,AAAA", b"x" * 4096)
        ],
    )
    exhausted = budget_module.ImageBudget(1)
    assert exhausted.try_reserve() is True
    monkeypatch.setattr(
        budget_module,
        "peek_budget",
        lambda _task_id, _product_draft_id: exhausted,
    )
    calls: list[int] = []

    def _generate(**_kwargs):
        calls.append(1)
        return SimpleNamespace(content=b"x" * 2048, model="m")

    monkeypatch.setattr(
        service, "_media_processor", lambda: SimpleNamespace(generate=_generate)
    )

    paths, via_ai = service._generate_person_usage_photo(
        12,
        7,
        ["https://example.com/source.jpg"],
        title="Wire Rope Cutter",
        category="hand_tools",
        ai_notes=notes,
        count_budget=True,
        product_draft_id=7,
    )

    assert paths == [] and via_ai is False and calls == []
    assert "detail_images:person-usage:budget-exhausted" in notes


def test_process_force_import_enables_explicit_grid_quality_override(monkeypatch) -> None:
    service = _process_service(monkeypatch)
    captured: dict[str, object] = {}
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
        },
    )
    def generate_grid(*_args, **kwargs):
        captured["allow_quality_override"] = kwargs.get("allow_quality_override")
        return GridImageOutput(
            carousel_urls=tuple(f"https://example.com/forced-{index}.jpg" for index in range(4)),
            attempt_count=1,
            provider_status_class="quality_override",
        )

    monkeypatch.setattr(service, "_generate_grid_images", generate_grid)

    settings = {**_settings(), "force_import_draft_ids": [7]}
    result = service._process_one({"id": 1}, _draft(), settings, False, task_id=12)

    assert captured["allow_quality_override"] is True
    assert result["status"] == "completed"
    assert len(result["result"]["carousel_image_paths"]) == 4
    assert result["result"]["provider_status_classes"]["four_grid"] == "quality_override"


BATCH_GUIDELINE = "GUARD: render exactly five fingers, crisp printed labels, stable proportions."


def test_process_injects_batch_image_prompt_into_live_grid_chain(monkeypatch) -> None:
    """「本批次辅助提词」必须真正传到实际被调用的轮播生图链路（_process_one 主路径）。

    回归点：媒体「提前启动」分支调用 _generate_grid_images 时，必须把批次的
    batch_image_prompt 一并传入，否则该提词在真正生图前被静默丢弃。
    """
    service = _process_service(monkeypatch)
    captured: dict[str, object] = {}
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(
        service,
        "_generate_doubao_text",
        lambda *args, **kwargs: {
            "title": "Insulated Stainless Steel Travel Mug, 500 ml Portable Drink Cup",
            "description": VALID_DESCRIPTION,
            "variant_translations": {},
        },
    )

    def generate_grid(*_args, **kwargs):
        captured["batch_image_prompt"] = kwargs.get("batch_image_prompt")
        return GridImageOutput(
            carousel_urls=tuple(f"https://example.com/grid-{index}.jpg" for index in range(4)),
            attempt_count=1,
            provider_status_class="success",
        )

    monkeypatch.setattr(service, "_generate_grid_images", generate_grid)

    settings = {**_settings(), "batch_image_prompt": BATCH_GUIDELINE}
    result = service._process_one(
        {"id": 1},
        _draft(),
        settings,
        False,
        task_id=12,
        batch_image_prompt=BATCH_GUIDELINE,
    )

    assert result["status"] == "completed"
    assert captured["batch_image_prompt"] == BATCH_GUIDELINE
