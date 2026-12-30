from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import func, inspect, select

import wh_local.modules.product_processing.service as service_module
from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.orm import (
    ProcessingTaskItemRow,
    ProcessingTaskRow,
    ProductDraftRow,
)
from wh_local.modules.product_processing.infrastructure.repository import (
    ProductProcessingRepository,
    dumps,
)
from wh_local.modules.product_processing.service import ProductProcessingConflict, ProductProcessingService


def _service(tmp_path: Path) -> ProductProcessingService:
    return ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )


def _draft(service: ProductProcessingService, title: str) -> dict:
    return service.create_draft(
        {"source_type": "manual", "title": title, "product_name": title},
        workspace_id="local",
    )[0]


def test_history_source_lookup_uses_latest_nonduplicate_exact_title_in_workspace(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    def add_history(
        *, workspace: str, skc: str, title: str, offer_id: str, updated_at: str
    ) -> None:
        with service.repository.database.sessions.begin() as session:
            task = ProcessingTaskRow(
                workspace_id=workspace,
                title="history",
                status="completed",
                total_count=1,
                success_count=1,
                created_at=updated_at,
                updated_at=updated_at,
            )
            task.items.append(
                ProcessingTaskItemRow(
                    skc=skc,
                    title=title,
                    status="completed",
                    result_json=dumps(
                        {
                            "skc": skc,
                            "optimized_title": title,
                            "source_url": f"https://detail.1688.com/offer/{offer_id}.html",
                        }
                    ),
                    created_at=updated_at,
                    updated_at=updated_at,
                )
            )
            session.add(task)

    add_history(
        workspace="workspace",
        skc="older-valid",
        title="Fancy Mug",
        offer_id="333333",
        updated_at="2026-08-01T00:00:00+00:00",
    )
    add_history(
        workspace="workspace",
        skc="duplicate",
        title="  FANCY   MUG  ",
        offer_id="222222",
        updated_at="2026-08-02T00:00:00+00:00",
    )
    add_history(
        workspace="workspace",
        skc="newer-candidate",
        title="Fancy Mug",
        offer_id="666666",
        updated_at="2026-08-02T12:00:00+00:00",
    )
    add_history(
        workspace="workspace",
        skc="current-skc",
        title="Fancy Mug",
        offer_id="111111",
        updated_at="2026-08-03T00:00:00+00:00",
    )
    add_history(
        workspace="other-workspace",
        skc="other-user",
        title="Fancy Mug",
        offer_id="999999",
        updated_at="2026-08-04T00:00:00+00:00",
    )
    add_history(
        workspace="workspace",
        skc="fuzzy-only",
        title="Fancy Mug Set",
        offer_id="444444",
        updated_at="2026-08-05T00:00:00+00:00",
    )

    matched = service.latest_completed_sources_by_title(
        [
            {
                "skc": "current-skc",
                # This captured title is intentionally wrong. The lookup must
                # resolve the current SKC's stored AI title instead.
                "title": "captured title must not be used",
                "excluded_offer_ids": ["222222"],
            }
        ],
        workspace_id="workspace",
    )

    assert [item["history_skc"] for item in matched["current-skc"]] == [
        "newer-candidate",
        "older-valid",
    ]
    assert matched["current-skc"][0]["source_url"].endswith("/666666.html")
    assert matched["current-skc"][1]["source_url"].endswith("/333333.html")
    assert matched["current-skc"][0]["current_ai_title"] == "Fancy Mug"


def test_history_source_lookup_requires_current_skc_ai_title(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with service.repository.database.sessions.begin() as session:
        task = ProcessingTaskRow(
            workspace_id="workspace",
            title="history",
            status="completed",
            total_count=1,
            success_count=1,
        )
        task.items.append(
            ProcessingTaskItemRow(
                skc="other-skc",
                title="Captured title",
                status="completed",
                result_json=dumps(
                    {
                        "skc": "other-skc",
                        "optimized_title": "Captured title",
                        "source_url": "https://detail.1688.com/offer/555555.html",
                    }
                ),
            )
        )
        session.add(task)

    assert service.latest_completed_sources_by_title(
        [{"skc": "missing-current-skc", "title": "Captured title"}],
        workspace_id="workspace",
    ) == {}


def test_skip_duplicates_marks_only_drafts_in_created_task(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    processed = _draft(service, "already processed")
    pending = _draft(service, "pending")
    service.repository.mark_drafts_status([processed["id"]], "processed", workspace_id="local")
    monkeypatch.setattr(service, "_launch_background_execute", lambda *_args: True)

    response = service.process_drafts(
        {
            "draft_ids": [processed["id"], pending["id"]],
            "skip_duplicates": True,
            "async_mode": True,
        },
        idempotency_key="skip-once",
        workspace_id="local",
    )

    assert response["total_count"] == 1
    assert service.get_draft(processed["id"])["status"] == "processed"
    assert service.get_draft(pending["id"])["status"] == "processing"


@pytest.mark.parametrize("scope,count,allowed", [
    (["marketing_images"], 49, True),
    (["marketing_images"], 50, True),
    (["marketing_images"], 51, False),
    (["title"], 51, True),
])
def test_marketing_batch_request_limit(scope, count, allowed) -> None:
    from wh_local.modules.product_processing.api.schemas import DraftProcessRequest

    payload = {"draft_ids": list(range(1, count + 1)), "processing_scope": scope}
    if allowed:
        assert len(DraftProcessRequest(**payload).draft_ids) == count
    else:
        with pytest.raises(ValueError, match="精选处理每次最多 50 个商品"):
            DraftProcessRequest(**payload)


def test_marketing_batch_request_counts_unique_effective_products() -> None:
    from wh_local.modules.product_processing.api.schemas import DraftProcessRequest

    for payload in [
        {"draft_ids": list(range(1, 51)) * 2, "marketing_images": True},
        {"draft_ids": list(range(1, 52)), "max_products": 50, "processing_scope": ["marketing_images"]},
    ]:
        assert DraftProcessRequest(**payload).marketing_images is True
    with pytest.raises(ValueError, match="精选处理每次最多 50 个商品"):
        DraftProcessRequest(draft_ids=list(range(1, 52)), marketing_images=True)


@pytest.mark.parametrize("options", [
    {"processing_scope": ["marketing_images"]},
    {"marketing_images": True},
])
def test_marketing_oversized_batch_rejected_before_side_effects(tmp_path: Path, monkeypatch, options) -> None:
    service = _service(tmp_path)

    def unexpected(*_args, **_kwargs):
        pytest.fail("oversized marketing request must not load drafts, reconcile, create or launch a task")

    monkeypatch.setattr(service.repository, "get_drafts", unexpected)
    monkeypatch.setattr(service.repository, "create_task", unexpected)
    monkeypatch.setattr(service, "reconcile_open_batches", unexpected)
    monkeypatch.setattr(service, "_launch_background_execute", unexpected)
    with pytest.raises(ValueError, match="精选处理每次最多 50 个商品"):
        service.process_drafts({
            **options,
            "draft_ids": list(range(1, 52)),
            "_billing": {"account_id": "test-account", "remote_token": "test-token"},
        })


@pytest.mark.parametrize("count,scope,max_products", [
    (49, ["marketing_images"], 0),
    (50, ["marketing_images"], 0),
    (51, ["title"], 0),
    (51, ["marketing_images"], 50),
])
def test_marketing_batch_service_boundary(tmp_path: Path, monkeypatch, count, scope, max_products) -> None:
    service = _service(tmp_path)
    drafts = [_draft(service, f"batch-limit-{index}") for index in range(count)]
    monkeypatch.setattr(service, "_launch_background_execute", lambda *_args: True)
    response = service.process_drafts({
        "draft_ids": [draft["id"] for draft in drafts],
        "processing_scope": scope,
        "max_products": max_products,
        "async_mode": True,
    })
    assert response["total_count"] == (max_products or count)


def test_non_preflight_submission_claims_draft_atomically_and_rejects_duplicate(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "claim-once")
    monkeypatch.setattr(service, "_launch_background_execute", lambda *_args: True)
    payload = {
        "draft_ids": [draft["id"]],
        "processing_scope": ["marketing_images"],
        "async_mode": True,
    }

    first = service.process_drafts(payload)
    with pytest.raises(ProductProcessingConflict, match="正在处理"):
        service.process_drafts(payload)

    assert first["total_count"] == 1
    assert service.repository.get_drafts([draft["id"]])[0]["status"] == "processing"
    with service.repository.database.sessions() as session:
        assert session.scalar(select(func.count()).select_from(ProcessingTaskRow)) == 1


def test_single_idempotency_is_checked_before_creating_draft(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(service, "_launch_background_execute", lambda *_args: True)

    first = service.process_single(
        {"title": "same product", "async_mode": True},
        idempotency_key="single-once",
        workspace_id="local",
    )
    second = service.process_single(
        {"title": "same product", "async_mode": True},
        idempotency_key="single-once",
        workspace_id="local",
    )

    assert second["task_id"] == first["task_id"]
    with service.repository.database.sessions() as session:
        assert session.scalar(select(func.count()).select_from(ProductDraftRow)) == 1


def test_retry_resets_only_selected_failed_items_and_preserves_success(tmp_path: Path) -> None:
    service = _service(tmp_path)
    drafts = [_draft(service, title) for title in ("success", "retry", "leave failed")]
    task = service.repository.create_task(
        title="retry",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id="local",
    )
    for item, status in zip(task["items"], ("completed", "failed", "attention_required"), strict=True):
        service.repository.update_item_progress(
            task["id"], item["id"], status=status, result={"marker": status}, workspace_id="local"
        )

    service.repository.set_task_status(task["id"], "partial_failure")
    assert service.repository.reset_failed_items(task["id"], "local", draft_ids=[drafts[1]["id"]]) is True
    refreshed = service.repository.get_task(task["id"], "local")

    assert [item["status"] for item in refreshed["items"]] == ["completed", "pending", "attention_required"]
    assert refreshed["success_count"] == 1
    assert refreshed["failed_count"] == 1


def test_force_new_marketing_task_can_claim_processed_draft_only(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "processed marketing item")
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft["id"]).status = "processed"

    task = service.repository.create_task(
        title="marketing retest",
        preflight_only=False,
        settings={"marketing_images": True, "force_new_task": True},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
        claim_drafts=True,
        claimable_statuses=("draft", "processed"),
    )

    assert task["status"] == "queued"
    assert service.repository.get_draft(draft["id"])["status"] == "processing"


def test_normal_task_cannot_claim_processed_draft(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "processed item")
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft["id"]).status = "processed"

    with pytest.raises(ValueError, match="正在处理"):
        service.repository.create_task(
            title="ordinary retest",
            preflight_only=False,
            settings={},
            drafts=[draft],
            idempotency_key=None,
            workspace_id="local",
            claim_drafts=True,
        )

    assert service.repository.get_draft(draft["id"])["status"] == "processed"


def _failed_retry_task(service: ProductProcessingService, *, workspace_id: str = "local") -> tuple[dict, list[dict]]:
    drafts = [
        service.create_draft(
            {"source_type": "manual", "title": f"retry-{index}"}, workspace_id=workspace_id
        )[0]
        for index in range(2)
    ]
    task = service.repository.create_task(
        title="retry claim",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id=workspace_id,
        claim_drafts=True,
    )
    assert service.repository.claim_task_execution(task["id"], workspace_id) is True
    failed = service.repository.fail_task_execution(task["id"], "retry failure", workspace_id)
    assert failed["status"] == "failed"
    return failed, drafts


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "partial_failure", "cancelled"])
def test_retry_claim_blocks_new_task_submission(tmp_path: Path, terminal_status: str) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service, workspace_id="workspace")
    service.repository.set_task_status(task["id"], terminal_status, "workspace")

    assert service.repository.reset_failed_items(task["id"], "workspace") is True
    with pytest.raises(ValueError, match="正在处理"):
        service.repository.create_task(
            title="duplicate",
            preflight_only=False,
            settings={},
            drafts=drafts,
            idempotency_key=None,
            workspace_id="workspace",
            claim_drafts=True,
        )

    refreshed = service.repository.get_task(task["id"], "workspace")
    assert refreshed["status"] == "queued"
    assert refreshed["failed_count"] == 0
    assert all(item["status"] == "pending" and item["result"] == {} for item in refreshed["items"])
    assert all(
        draft["status"] == "processing"
        for draft in service.repository.get_drafts([draft["id"] for draft in drafts], workspace_id="workspace")
    )
    with service.repository.database.sessions() as session:
        assert session.scalar(select(func.count()).select_from(ProcessingTaskRow)) == 1


def test_retry_rolls_back_all_claims_when_new_task_owns_one_draft(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service)
    new_task = service.repository.create_task(
        title="new owner",
        preflight_only=False,
        settings={},
        drafts=[drafts[1]],
        idempotency_key=None,
        claim_drafts=True,
    )
    before_drafts = service.repository.get_drafts([draft["id"] for draft in drafts])

    with pytest.raises(ValueError, match="正在处理"):
        service.repository.reset_failed_items(task["id"])

    assert service.repository.get_task(task["id"]) == task
    assert service.repository.get_task(new_task["id"]) == new_task
    assert service.repository.get_drafts([draft["id"] for draft in drafts]) == before_drafts
    assert service.repository.get_draft(drafts[0]["id"])["status"] == "draft"


@pytest.mark.parametrize("unavailable", ["deleted", "missing", "other_workspace"])
def test_retry_rejects_unavailable_draft_without_partial_changes(tmp_path: Path, unavailable: str) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service)
    with service.repository.database.sessions.begin() as session:
        draft = session.get(ProductDraftRow, drafts[1]["id"])
        if unavailable == "missing":
            session.delete(draft)
        elif unavailable == "deleted":
            draft.status = "deleted"
        else:
            draft.workspace_id = "other"
    before = service.repository.get_task(task["id"])
    before_drafts = service.repository.get_drafts([draft["id"] for draft in drafts])

    with pytest.raises(ValueError, match="草稿"):
        service.repository.reset_failed_items(task["id"])

    assert service.repository.get_task(task["id"]) == before
    assert service.repository.get_drafts([draft["id"] for draft in drafts]) == before_drafts


@pytest.mark.parametrize("status", ["queued", "running", "paused"])
def test_retry_rejects_nonterminal_task(tmp_path: Path, status: str) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service)
    before = service.repository.set_task_status(task["id"], status)

    assert service.repository.reset_failed_items(task["id"]) is False
    assert service.repository.get_task(task["id"]) == before
    assert all(service.repository.get_draft(draft["id"])["status"] == "draft" for draft in drafts)


def test_retry_without_target_keeps_terminal_task_and_drafts_unchanged(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service)

    assert service.repository.reset_failed_items(task["id"], draft_ids=[999999]) is False
    assert service.repository.reset_failed_items(task["id"], "other") is False
    assert service.repository.reset_failed_items(999999) is False
    assert service.repository.get_task(task["id"]) == task
    assert all(service.repository.get_draft(draft["id"])["status"] == "draft" for draft in drafts)


def test_retry_cannot_reset_other_failed_items_while_first_retry_queued(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, drafts = _failed_retry_task(service)
    assert service.repository.reset_failed_items(task["id"], draft_ids=[drafts[0]["id"]]) is True
    first = service.repository.get_task(task["id"])

    assert service.repository.reset_failed_items(task["id"], draft_ids=[drafts[1]["id"]]) is False
    assert service.repository.get_task(task["id"]) == first
    assert service.repository.get_draft(drafts[1]["id"])["status"] == "draft"


def test_concurrent_retries_only_claim_task_once(tmp_path: Path) -> None:
    database = create_database(f"sqlite:///{(tmp_path / 'retry.sqlite3').as_posix()}")
    service = ProductProcessingService(ProductProcessingRepository(database), ProductProcessingAssets(tmp_path / "assets"))
    task, drafts = _failed_retry_task(service)
    barrier = Barrier(2)

    def retry(draft_id: int) -> bool:
        barrier.wait(timeout=10)
        return service.repository.reset_failed_items(task["id"], draft_ids=[draft_id])

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(retry, [draft["id"] for draft in drafts]))
        assert sorted(results) == [False, True]
        refreshed = service.repository.get_task(task["id"])
        assert refreshed["status"] == "queued"
        assert sorted(item["status"] for item in refreshed["items"]) == ["failed", "pending"]
        assert sorted(service.repository.get_draft(draft["id"])["status"] for draft in drafts) == ["draft", "processing"]
    finally:
        database.dispose()


def test_executor_failure_restores_unfinished_draft_for_retry(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "recover me")
    task = service.repository.create_task(
        title="failure",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    service.repository.mark_drafts_status([draft["id"]], "processing", workspace_id="local")
    assert service.repository.claim_task_execution(task["id"], "local") is True

    failed = service.repository.fail_task_execution(task["id"], "executor exploded", "local")

    assert failed["status"] == "failed"
    assert failed["items"][0]["status"] == "failed"
    assert service.get_draft(draft["id"])["status"] == "draft"


def test_single_product_partial_marketing_layouts_finish_as_partial_failure(tmp_path: Path) -> None:
    """单商品部分版式失败：任务应标部分失败、计成功并可进入预检，而不是整单失败。"""
    service = _service(tmp_path)
    draft = _draft(service, "partial marketing")
    task = service.repository.create_task(
        title="partial marketing",
        preflight_only=False,
        settings={"marketing_images": True},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    item = task["items"][0]
    assert service.repository.claim_task_execution(task["id"], "local") is True
    finished = service.repository.finish_task(
        task["id"],
        [{
            "item_id": item["id"],
            "status": "attention_required",
            "title": "Partial Product",
            "result": {
                "status": "attention_required",
                "optimized_title": "Partial Product",
                "partial_result": True,
                "media_integrity": {
                    "ok": False,
                    "marketing": {
                        "requested": ["feature_cards", "infographic_hero"],
                        "completed": ["feature_cards"],
                        "auto_detail": True,
                        "auto_person": True,
                    },
                    "blockers": ["精选版式未齐：infographic_hero"],
                },
            },
        }],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="local",
    )

    assert finished["status"] == "partial_failure"
    assert finished["success_count"] == 1
    assert finished["failed_count"] == 0


def test_executor_failure_after_all_items_succeed_keeps_task_completed(tmp_path: Path) -> None:
    """批次收尾异常（如自动导出）不能把已经全部成功的任务判成「部分失败」。"""
    service = _service(tmp_path)
    draft = _draft(service, "already done")
    task = service.repository.create_task(
        title="export failure",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    item = task["items"][0]
    assert service.repository.claim_task_execution(task["id"], "local") is True
    service.repository.update_item_progress(
        task["id"],
        item["id"],
        status="completed",
        result={"status": "completed"},
        workspace_id="local",
    )

    finished = service.repository.fail_task_execution(
        task["id"], "没有可导出的 AI 处理图", "local"
    )

    assert finished["status"] == "completed"
    assert finished["success_count"] == 1
    assert finished["failed_count"] == 0
    assert finished["items"][0]["status"] == "completed"


def test_deferred_media_skips_legacy_workbook(tmp_path: Path) -> None:
    """生成图仍是本地预审资产时，批次结束不生成旧版自动导出表。"""
    service = _service(tmp_path)
    local_media_row = {
        "title": "local media",
        "processing_scope": ["four_grid", "detail_images"],
        "carousel_image_paths": [
            "/api/product-processing/preview/assets/asset-a/content"
        ],
        "detail_image_paths": [
            "/api/product-processing/preview/assets/asset-b/content"
        ],
    }
    assert service_module._generated_media_deferred([local_media_row]) is True
    assert service_module._generated_media_deferred(
        [{**local_media_row, "processing_scope": ["marketing_images"]}]
    ) is True
    assert service_module._generated_media_deferred(
        [{**local_media_row, "carousel_image_paths": ["https://cdn.example.com/a.jpg"]}]
    ) is False

    paths = service.assets.write_task_outputs(
        1,
        [local_media_row],
        [],
        include_video_manifest=False,
        defer_workbook=True,
    )

    assert paths.workbook is None
    assert paths.errors.exists()


def test_delete_undo_restores_only_latest_workspace_batch(tmp_path: Path) -> None:
    service = _service(tmp_path)
    first = _draft(service, "first")
    second = _draft(service, "second")
    other = service.create_draft(
        {"source_type": "manual", "title": "other workspace", "product_name": "other workspace"},
        workspace_id="other",
    )[0]
    service.delete_drafts([first["id"], second["id"]], workspace_id="local")
    service.delete_drafts([other["id"]], workspace_id="other")

    restored = service.restore_drafts([second["id"], first["id"], other["id"]], workspace_id="local")

    assert restored == {
        "restored_count": 2,
        "ids": [second["id"], first["id"]],
        "status": "draft",
    }
    assert service.get_draft(first["id"], workspace_id="local")["status"] == "draft"
    assert service.get_draft(second["id"], workspace_id="local")["status"] == "draft"
    assert service.repository.get_draft(other["id"], include_deleted=True, workspace_id="other")["status"] == "deleted"
    assert service.restore_drafts([first["id"]], workspace_id="local")["restored_count"] == 0


def test_clear_rejects_non_terminal_task(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "running")
    task = service.repository.create_task(
        title="running",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )

    with pytest.raises(ProductProcessingConflict):
        service.clear_task(task["id"], "local")


def test_media_config_prefers_independent_system_image_provider(monkeypatch) -> None:
    monkeypatch.setattr(
        service_module,
        "resolve_ai_provider",
        lambda: {
            "api_key": "text-key",
            "base_url": "https://text.example/v1",
            "image_model": "fallback-image",
            "reference_image_model": "fallback-reference",
            "image_models": [],
            "_sys_image_ai": {
                "base_url": "https://image.example/v1",
                "api_key": "image-key",
                "model": "image-model",
                "reference_model": "reference-model",
            },
            "_sys_limits": {},
        },
    )

    config = ProductProcessingService._media_config_provider()

    assert config["image"]["base_url"] == "https://image.example/v1"
    assert config["image"]["api_key"] == "image-key"
    assert config["limits"]["image_workers"] == 4


def test_engine_status_reports_enabled_capability_blockers_without_provider_probe(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)

    class _LocalMediaStatus:
        def __init__(self, **_kwargs) -> None:
            pass

        def status(self) -> dict:
            return {"image_configured": False}

    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    monkeypatch.setattr(
        service_module,
        "default_config",
        lambda: SimpleNamespace(customer_auth_base_url=""),
    )
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: True)
    monkeypatch.setattr(
        service_module,
        "ocr_diagnostics",
        lambda: {"ready": False, "reason": "RapidOCR 模型不可用"},
    )
    monkeypatch.setattr(service_module, "_media_types", lambda: (_LocalMediaStatus, RuntimeError, RuntimeError))
    monkeypatch.setattr(
        service_module,
        "resolve_ai_provider",
        lambda: {
            "provider": "test",
            "base_url": "https://relay.example/v1",
            "api_key": "",
            "text_model": "text-model",
            "image_model": "image-model",
            "reference_image_model": "image-model",
        },
    )
    status = service.engine_status()

    assert status["ready"] is False
    assert status["diagnostics"]["capabilities"]["text_ai"]["ready"] is False
    assert status["diagnostics"]["capabilities"]["image_ai"]["ready"] is False
    assert status["diagnostics"]["capabilities"]["ocr"]["reason"] == "RapidOCR 模型不可用"
    assert status["unavailable_reasons"] == [
        "文本 AI 已启用，但未配置客户认证服务地址",
        "图片 AI 已启用，但客户认证服务地址、服务端图片网关或 Pillow 图片依赖不可用",
        "RapidOCR 模型不可用",
    ]


def test_engine_status_splits_doubao_text_key_from_image_provider(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)

    class _LocalMediaStatus:
        def __init__(self, **_kwargs) -> None:
            pass

        def status(self) -> dict:
            return {"image_configured": False}

    monkeypatch.setenv("ARK_API_KEY", "server-side-ark-key")
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: False)
    monkeypatch.setattr(
        service_module,
        "_media_types",
        lambda: (_LocalMediaStatus, RuntimeError, RuntimeError),
    )
    monkeypatch.setattr(
        service_module,
        "resolve_ai_provider",
        lambda: {
            "provider": "test",
            "base_url": "",
            "api_key": "",
            "image_model": "",
            "reference_image_model": "",
        },
    )

    status = service.engine_status()

    assert status["diagnostics"]["capabilities"]["text_ai"]["ready"] is True
    assert status["diagnostics"]["capabilities"]["image_ai"]["ready"] is False
    assert status["diagnostics"]["config"]["ai_provider"] == "server-managed"
    assert status["diagnostics"]["config"]["ai_configured"] is True


def test_engine_status_server_managed_ai_needs_auth_base_url_not_local_keys(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)

    class _ServerMediaStatus:
        def __init__(self, **_kwargs) -> None:
            pass

        def status(self) -> dict:
            return {"image_configured": True, "backup_image_configured": False}

    monkeypatch.delenv("ARK_API_KEY", raising=False)
    monkeypatch.delenv("WH_AI_API_KEY", raising=False)
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: False)
    monkeypatch.setattr(
        service_module,
        "default_config",
        lambda: SimpleNamespace(customer_auth_base_url="https://auth.example.test"),
    )
    monkeypatch.setattr(
        service_module,
        "_media_types",
        lambda: (_ServerMediaStatus, RuntimeError, RuntimeError),
    )
    monkeypatch.setattr(
        service_module.importlib.util,
        "find_spec",
        lambda _name: object(),
    )

    status = service.engine_status()

    assert status["diagnostics"]["capabilities"]["text_ai"] == {
        "enabled": True,
        "ready": True,
        "reason": "",
    }
    assert status["diagnostics"]["capabilities"]["image_ai"]["ready"] is True
    assert status["diagnostics"]["config"]["ai_provider"] == "server-managed"
    assert status["diagnostics"]["config"]["ai_configured"] is True


def test_engine_status_server_managed_ai_fails_closed_without_auth_base_url(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)

    class _ServerMediaStatus:
        def __init__(self, **_kwargs) -> None:
            pass

        def status(self) -> dict:
            return {"image_configured": True}

    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: False)
    monkeypatch.setattr(
        service_module,
        "default_config",
        lambda: SimpleNamespace(customer_auth_base_url=""),
    )
    monkeypatch.setattr(
        service_module,
        "_media_types",
        lambda: (_ServerMediaStatus, RuntimeError, RuntimeError),
    )

    status = service.engine_status()

    assert status["diagnostics"]["capabilities"]["text_ai"]["ready"] is False
    assert status["diagnostics"]["capabilities"]["image_ai"]["ready"] is False
    assert all("ARK_API_KEY" not in reason for reason in status["unavailable_reasons"])


def test_long_item_refreshes_employee_visible_heartbeat(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "slow item")
    task = service.repository.create_task(
        title="heartbeat",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    monkeypatch.setattr(service_module, "_TASK_HEARTBEAT_SECONDS", 0.01)
    heartbeat_seen = service_module.threading.Event()
    original_update = service.repository.update_item_progress

    def track_update(*args, **kwargs):
        result = original_update(*args, **kwargs)
        if "心跳正常" in str(kwargs.get("reason") or ""):
            heartbeat_seen.set()
        return result

    monkeypatch.setattr(service.repository, "update_item_progress", track_update)

    def slow_operation() -> dict:
        assert heartbeat_seen.wait(timeout=1.0)
        return {"status": "completed"}

    result = service._run_with_item_heartbeat(
        task["id"],
        task["items"][0]["id"],
        "local",
        slow_operation,
    )
    refreshed = service.repository.get_task(task["id"], "local")

    assert result == {"status": "completed"}
    assert refreshed["items"][0]["status"] == "running"
    assert "心跳正常" in refreshed["items"][0]["reason"]
    assert refreshed["items"][0]["updated_at"] > task["items"][0]["updated_at"]


def test_stage_receipt_upsert_is_workspace_scoped_and_preserves_creation(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "receipt")
    task = service.repository.create_task(
        title="receipt",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    item_id = task["items"][0]["id"]

    first = service.repository.upsert_stage_receipt(
        task["id"],
        item_id,
        "structured_text",
        input_hash="hash-one",
        output_data={"title": "first", "workspace_id": "untrusted-client-value"},
        workspace_id="local",
    )
    second = service.repository.upsert_stage_receipt(
        task["id"],
        item_id,
        "structured_text",
        input_hash="hash-two",
        output_data={"title": "second"},
        workspace_id="local",
    )

    assert second["id"] == first["id"]
    assert second["created_at"] == first["created_at"]
    assert second["workspace_id"] == "local"
    assert second["input_hash"] == "hash-two"
    assert second["output"] == {"title": "second"}
    assert service.repository.load_stage_receipt(
        task["id"], item_id, "structured_text", workspace_id="other"
    ) is None
    with pytest.raises(LookupError):
        service.repository.upsert_stage_receipt(
            task["id"],
            item_id,
            "structured_text",
            input_hash="attacker-hash",
            output_data={"title": "overwrite"},
            workspace_id="other",
        )


def test_stage_receipt_invalid_and_downstream_deletes_are_item_scoped(tmp_path: Path) -> None:
    service = _service(tmp_path)
    drafts = [_draft(service, title) for title in ("one", "two")]
    task = service.repository.create_task(
        title="receipts",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id="local",
    )
    first_item, second_item = (item["id"] for item in task["items"])
    for item_id in (first_item, second_item):
        for stage in ("structured_text", "images", "dimensions"):
            service.repository.upsert_stage_receipt(
                task["id"],
                item_id,
                stage,
                input_hash=f"{item_id}-{stage}",
                output_data={"stage": stage},
                workspace_id="local",
            )

    assert service.repository.delete_invalid_stage_receipt(
        task["id"],
        first_item,
        "structured_text",
        expected_input_hash="changed-input",
        workspace_id="local",
    ) is True
    assert service.repository.delete_downstream_stage_receipts(
        task["id"],
        first_item,
        ["images", "dimensions", "images"],
        workspace_id="local",
    ) == 2

    assert service.repository.load_stage_receipt(
        task["id"], first_item, "structured_text", workspace_id="local"
    ) is None

    assert service.repository.load_stage_receipt(
        task["id"], second_item, "images", workspace_id="local"
    )["output"] == {"stage": "images"}


def test_light_task_outputs_skip_large_result_payload(tmp_path: Path) -> None:
    """任务页每秒轮询：light 模式只带失败判定字段，不返回完整 result_json。"""
    service = _service(tmp_path)
    drafts = [_draft(service, "ok"), _draft(service, "bad")]
    task = service.repository.create_task(
        title="light outputs",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id="local",
    )
    service.repository.finish_task(
        task["id"],
        [
            {
                "item_id": task["items"][0]["id"],
                "status": "completed",
                "reason": "",
                "result": {
                    "optimized_title": "ok", "description": "x" * 20000,
                    "media_integrity": {
                        "marketing": {
                            "requested": ["infographic_hero", "headline_hero"],
                            "completed": ["infographic_hero"],
                            "warnings": ["材质微距已降级为真实材质近景"],
                        },
                        "unrelated_large_payload": "z" * 20000,
                    },
                },
            },
            {
                "item_id": task["items"][1]["id"],
                "status": "failed",
                "reason": "上游识别不到",
                "result": {
                    "failure_class": "technical_retryable",
                    "retryable": True,
                    "operator_hint": "请更换链接",
                    "debug_hint": "provider exploded",
                    "description": "y" * 20000,
                },
            },
        ],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="local",
    )

    full = service.task_outputs(task["id"], workspace_id="local")
    light = service.task_outputs(task["id"], light=True, workspace_id="local")

    assert light["items"][0]["result"] == {
        "has_result_images": False,
        "media_integrity": {"marketing": {
            "requested": ["infographic_hero", "headline_hero"],
            "completed": ["infographic_hero"],
            "warnings": ["材质微距已降级为真实材质近景"],
        }},
    }
    assert full["items"][1]["result"]["description"] == "y" * 20000
    assert "description" not in light["items"][1]["result"]
    assert light["items"][1]["result"] == {
        "has_result_images": False,
        "failure_class": "technical_retryable",
        "retryable": True,
        "operator_hint": "请更换链接",
        "debug_hint": "provider exploded",
    }
    # 计数与失败分类必须与完整视图一致，否则任务页会显示错的失败统计。
    assert light["failed_count"] == full["failed_count"] == 1
    assert light["success_count"] == full["success_count"] == 1
    assert (
        light["manifest"]["item_counts"]["technical_retryable"]
        == full["manifest"]["item_counts"]["technical_retryable"]
        == 1
    )


@pytest.mark.parametrize("image_key", [
    "carousel_image_paths", "detail_image_paths", "provider_original_image_paths",
])
def test_light_task_outputs_detect_only_nonblank_image_array_strings(image_key: str) -> None:
    repository = ProductProcessingRepository(create_database("sqlite:///:memory:"))
    cases = [
        ({}, False),
        ({"partial_result": True, "has_result_images": True, "image_url": "/source.jpg"}, False),
        ({image_key: []}, False),
        ({image_key: [""]}, False),
        ({image_key: [" \t\n\r\v\f\u00a0\u3000\ufeff"]}, False),
        ({image_key: [None, False, True, 0, 123, {}, {"path": "/not-a-string.jpg"}, ["/nested.jpg"]]}, False),
        ({image_key: None}, False),
        ({image_key: "/not-an-array.jpg"}, False),
        ({image_key: {"path": "/not-an-array.jpg"}}, False),
        ({image_key: ["/offline.jpg"]}, True),
        ({image_key: [None, "", "  ", "/offline.jpg"]}, True),
        ({image_key: ["/offline.jpg"] * 1000, "description": "x" * 20000}, True),
    ]
    try:
        with repository.database.sessions.begin() as session:
            task = ProcessingTaskRow(title="light image checks", status="failed", total_count=len(cases))
            task.items = [
                ProcessingTaskItemRow(title=str(index), status="attention_required", result_json=dumps(result))
                for index, (result, _) in enumerate(cases)
            ]
            session.add(task)

        items = repository.get_task_items_light(task.id)

        assert len(items) == len(cases)
        for item, (_, expected) in zip(items, cases, strict=True):
            assert item["result"] == {"has_result_images": expected}, item["title"]
            assert item["result"]["has_result_images"] is expected
            assert len(dumps(item["result"])) < 40
    finally:
        repository.database.dispose()


def test_light_task_outputs_zero_success_keeps_image_marker_and_marketing_summary(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    marketing = {"requested": ["a", "b"], "completed": ["a"], "warnings": []}
    with service.repository.database.sessions.begin() as session:
        task = ProcessingTaskRow(title="zero success", status="failed", total_count=1, success_count=0)
        task.items.append(ProcessingTaskItemRow(
            title="partial", status="attention_required", result_json=dumps({
                "carousel_image_paths": ["/partial.jpg"],
                "partial_result": True,
                "description": "x" * 20000,
                "media_integrity": {"marketing": marketing},
            }),
        ))
        session.add(task)

    def unexpected_full_task(*_args, **_kwargs):
        raise AssertionError("light query must not load the full task")

    monkeypatch.setattr(service.repository, "get_task", unexpected_full_task)
    light = service.task_outputs(task.id, light=True)

    assert light["success_count"] == 0
    assert light["items"][0]["result"] == {
        "has_result_images": True, "media_integrity": {"marketing": marketing},
    }


def test_retry_clears_terminal_result_but_keeps_stage_receipt(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "retry receipt")
    task = service.repository.create_task(
        title="retry receipt",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="local",
    )
    item_id = task["items"][0]["id"]
    service.repository.upsert_stage_receipt(
        task["id"],
        item_id,
        "structured_text",
        input_hash="stable-input",
        output_data={"title": "paid output"},
        workspace_id="local",
    )
    service.repository.update_item_progress(
        task["id"],
        item_id,
        status="failed",
        result={"terminal": "failure"},
        workspace_id="local",
    )

    service.repository.set_task_status(task["id"], "failed")
    assert service.repository.reset_failed_items(task["id"], "local") is True

    refreshed = service.repository.get_task(task["id"], "local")
    receipt = service.repository.load_stage_receipt(
        task["id"], item_id, "structured_text", workspace_id="local"
    )
    assert refreshed["items"][0]["status"] == "pending"
    assert refreshed["items"][0]["result"] == {}
    assert receipt["output"] == {"title": "paid output"}


def test_database_init_recreates_missing_stage_receipt_table(tmp_path: Path) -> None:
    database_url = f"sqlite:///{(tmp_path / 'legacy.sqlite3').as_posix()}"
    database = create_database(database_url)
    with database.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE product_processing_stage_receipts")
    database.dispose()

    reopened = create_database(database_url)
    try:
        assert "product_processing_stage_receipts" in inspect(reopened.engine).get_table_names()
    finally:
        reopened.dispose()


def test_generation_references_prefer_all_ready_local_images_then_remote_fallback(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    draft = _draft(service, "cached source references")
    main_url = "https://images.example.test/main.jpg"
    fallback_url = "https://images.example.test/fallback.jpg"
    service.repository.preserve_source_images(
        task_id=None,
        product_draft_id=draft["id"],
        source_urls=[main_url],
        detail_urls=[fallback_url],
    )

    paths_by_url: dict[str, str] = {}
    for image in service.repository.claim_syncable_source_images(draft["id"], "local"):
        path = service.assets.save_source_image(
            f"cached:{image['url']}".encode(),
            image["url"],
            "image/jpeg",
        )
        assert service.repository.complete_source_image(
            image["id"],
            str(path),
            image["_sync_claim_token"],
            "local",
        )
        paths_by_url[image["url"]] = str(path)

    values, local_count = service._generation_reference_values(
        draft["id"],
        [main_url],
        "local",
    )

    assert local_count == 2
    assert values[:2] == [paths_by_url[main_url], paths_by_url[fallback_url]]
    assert values[2:] == [main_url]
