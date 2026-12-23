from __future__ import annotations

import json
import time
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from wh_local.data_collection.public_image_fetch import FetchedPublicImage
from wh_local.modules.product_processing.domain.models import DailySelectionHandoffEnvelope
from wh_local.modules.product_processing.domain.preview_images import PreviewImageManifest
from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.media import GeneratedMedia
from wh_local.modules.product_processing.infrastructure.preview_image_repository import (
    PreviewSourceNotReady,
)
from wh_local.modules.product_processing.infrastructure.repository import ProductProcessingRepository
from wh_local.modules.product_processing.preview_image_service import PreviewImageService
from wh_local.modules.product_processing.service import (
    ProductProcessingService,
    ProductProcessingValidationError,
)


def test_single_product_partial_marketing_task_preview_is_exportable(tmp_path: Path) -> None:
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    draft = service.consume_daily_selection_handoffs([_v2_handoff()])["drafts"][0]
    task = service.repository.create_task(
        title="partial marketing",
        preflight_only=False,
        settings={"marketing_images": True},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    item = task["items"][0]
    service.repository.finish_task(
        task["id"],
        [{
            "item_id": item["id"],
            "status": "attention_required",
            "title": "Partial Product",
            "result": {
                "status": "attention_required",
                "optimized_title": "Partial Product",
                "processing_scope": ["marketing_images"],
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
        workspace_id="ws",
    )

    preview = service.task_preview(task["id"], workspace_id="ws")
    assert preview["task"]["status"] == "partial_failure"
    assert preview["task"]["success_count"] == 1
    assert preview["task"]["failed_count"] == 0
    assert preview["item_summary"]["exportable_count"] == 1
    assert preview["item_summary"]["failed_count"] == 0
    assert preview["items"][0]["exportable"] is True
    assert preview["items"][0]["processing_failed"] is False


def test_preview_export_readiness_blocks_incomplete_manifest() -> None:
    result = {
        "optimized_title": "Test Product",
        "processing_scope": ["four_grid", "detail_images"],
        "provider_status_classes": {"four_grid": "success"},
    }
    assets = [
        {"id": "a1", "publication_status": "ready"},
        {"id": "a2", "publication_status": "ready"},
    ]

    incomplete = PreviewImageService._preview_export_readiness(
        result,
        PreviewImageManifest(
            main_asset_id="a1",
            carousel_asset_ids=("a1", "a2"),
            detail_asset_ids=(),
        ),
        assets,
    )
    assert incomplete["exportable"] is False
    assert any("轮播图至少需 4 张" in item for item in incomplete["export_blockers"])
    assert any("详情图未生成" in item for item in incomplete["export_blockers"])

    complete_assets = [
        {"id": asset_id, "publication_status": "ready"}
        for asset_id in ("a1", "a2", "a3", "a4", "d1")
    ]
    complete = PreviewImageService._preview_export_readiness(
        result,
        PreviewImageManifest(
            main_asset_id="a1",
            carousel_asset_ids=("a1", "a2", "a3", "a4"),
            detail_asset_ids=("d1",),
        ),
        complete_assets,
    )
    assert complete["exportable"] is True
    assert complete["export_blockers"] == []


def test_preview_export_readiness_blocks_failed_link_even_with_complete_manifest() -> None:
    result = {
        "optimized_title": "Test Product",
        "processing_scope": ["four_grid", "detail_images"],
        "provider_status_classes": {"four_grid": "success"},
        "status": "attention_required",
        "partial_result": True,
        "media_integrity": {"ok": False},
    }
    assets = [
        {"id": asset_id, "publication_status": "ready", "bucket": "processed"}
        for asset_id in ("a1", "a2", "a3", "a4", "d1")
    ]
    readiness = PreviewImageService._preview_export_readiness(
        result,
        PreviewImageManifest(
            main_asset_id="a1",
            carousel_asset_ids=("a1", "a2", "a3", "a4"),
            detail_asset_ids=("d1",),
        ),
        assets,
    )
    assert readiness["exportable"] is False
    assert any("上游厂家" in item for item in readiness["export_blockers"])


def test_marketing_partial_layouts_are_exportable_but_all_failed_or_auto_gap_blocked() -> None:
    base = {
        "optimized_title": "Winter hat",
        "processing_scope": ["marketing_images"],
        "status": "attention_required",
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
    }
    assert PreviewImageService.lazy_export_readiness(base)["exportable"] is True
    assets = [{"id": "a1", "publication_status": "ready", "bucket": "processed"}]
    full = PreviewImageService._preview_export_readiness(
        base,
        PreviewImageManifest(main_asset_id="a1", carousel_asset_ids=("a1",)),
        assets,
    )
    assert full["exportable"] is True
    assert full["export_blockers"] == []

    all_failed = {
        **base,
        "media_integrity": {
            **base["media_integrity"],
            "marketing": {**base["media_integrity"]["marketing"], "completed": []},
        },
    }
    assert PreviewImageService.lazy_export_readiness(all_failed)["exportable"] is False

    auto_gap = {
        **base,
        "media_integrity": {
            **base["media_integrity"],
            "marketing": {**base["media_integrity"]["marketing"], "auto_detail": False},
        },
    }
    assert PreviewImageService.lazy_export_readiness(auto_gap)["exportable"] is False


def test_marketing_preview_keeps_actual_blocker_instead_of_supplier_blame() -> None:
    result = {
        "optimized_title": "Winter hat", "processing_scope": ["marketing_images"],
        "status": "attention_required", "partial_result": True,
        "media_integrity": {
            "ok": False, "marketing": {"completed": ["feature_cards"]},
            "blockers": ["精选版式未齐：infographic_hero"],
        },
    }
    readiness = PreviewImageService._preview_export_readiness(result, PreviewImageManifest(), [])
    assert readiness["exportable"] is False
    assert "精选版式未齐：infographic_hero" in readiness["export_blockers"]
    assert not any("上游厂家" in item for item in readiness["export_blockers"])
    lazy = PreviewImageService.lazy_export_readiness(result)
    assert lazy["exportable"] is False
    assert lazy["export_blockers"] == readiness["export_blockers"]


def test_preview_export_readiness_blocks_unprocessed_source_carousel() -> None:
    result = {
        "optimized_title": "Test Product",
        "processing_scope": ["four_grid", "detail_images"],
        # 老结果可能没有 four_grid 状态；只要四张轮播还是来源图就不能导出。
        "provider_status_classes": {},
    }
    assets = [
        {"id": "a1", "publication_status": "ready", "bucket": "source"},
        {"id": "a2", "publication_status": "ready", "bucket": "source"},
        {"id": "a3", "publication_status": "ready", "bucket": "source"},
        {"id": "a4", "publication_status": "ready", "bucket": "source"},
        {"id": "d1", "publication_status": "ready", "bucket": "processed"},
    ]
    readiness = PreviewImageService._preview_export_readiness(
        result,
        PreviewImageManifest(
            main_asset_id="a1",
            carousel_asset_ids=("a1", "a2", "a3", "a4"),
            detail_asset_ids=("d1",),
        ),
        assets,
    )
    assert readiness["exportable"] is False
    assert any("来源原图" in item for item in readiness["export_blockers"])


def _jpeg(color: str = "red") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (64, 64), color).save(buffer, format="JPEG", quality=94)
    return buffer.getvalue()


def _v2_handoff(index: int = 0) -> DailySelectionHandoffEnvelope:
    suffix = f"-{index}" if index else ""
    return DailySelectionHandoffEnvelope(
        handoff_id=f"h-proj{suffix}",
        run_id=f"run-proj{suffix}",
        candidate_id=f"c-proj{suffix}",
        workspace_id="ws",
        payload_json=json.dumps(
            {
                "candidate": {
                    "candidate_id": f"c-proj{suffix}",
                    "source_url": f"https://detail.example.com/proj{suffix}.html",
                    "source_title": f"Projection product {index}",
                },
                "images": {
                    "main": f"https://img.example.com/{index}/main.jpg",
                    "gallery": [f"https://img.example.com/{index}/gallery.jpg"],
                    "detail": [f"https://img.example.com/{index}/detail.jpg"],
                },
                "skus": [
                    {
                        "sku_id": f"sku-{index}",
                        "image_url": f"https://img.example.com/{index}/sku.jpg",
                        "spec_text": "blue",
                    }
                ],
                "attributes": {},
                "selection_metadata": {},
            },
            ensure_ascii=False,
        ),
        status="pending",
        idempotency_key=f"idem-proj{suffix}",
        created_at="2026-08-14T00:00:00+00:00",
    )


def _seeded_v2_product(tmp_path: Path, *, materialize: bool) -> tuple[ProductProcessingService, int, int]:
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    draft = service.consume_daily_selection_handoffs([_v2_handoff()])["drafts"][0]
    assert draft["media_contract_version"] == 2
    task = service.repository.create_task(
        title="projection",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    if materialize:
        service.media_assets.public_image_fetcher = lambda url: FetchedPublicImage(
            _jpeg("green"), "image/jpeg", url
        )
        service.media_assets.materialize_pending(workspace_id="ws")
    item = task["items"][0]
    result = {
        "product_draft_id": draft["id"],
        "optimized_title": "Projection product title",
        "description": "DURABLE - Projection product.",
        "skc": "PP-1",
        "sku": "SKU-1",
        "source_image_urls": [
            "https://img.example.com/main.jpg",
            "https://img.example.com/gallery.jpg",
        ],
        "source_detail_image_urls": ["https://img.example.com/detail.jpg"],
        "carousel_image_paths": [],
        "detail_image_paths": [],
        "product_dimensions": {"length_cm": 1, "width_cm": 1, "height_cm": 1, "weight_g": 1},
    }
    service.repository.finish_task(
        task["id"],
        [{"item_id": item["id"], "status": "completed", "reason": "", "result": result}],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )
    return service, int(task["id"]), int(draft["id"])


def test_v2_projection_exposes_original_main_gallery_sku_and_detail_without_copying(
    tmp_path: Path,
) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=True)
    preview = service.task_preview(task_id, workspace_id="ws")
    assets = preview["items"][0]["assets"]
    assert {(x["bucket"], x["source_kind"]) for x in assets} >= {
        ("source", "main"),
        ("source", "gallery"),
        ("source", "sku"),
        ("source", "detail"),
    }
    source = next(x for x in assets if x["source_kind"] == "main")
    assert source["media_asset_id"]
    assert source["preview_url"].startswith("/api/product-processing/media-assets/")
    assert source["media_status"] == "ready"
    # The proxy is not a storage authority; it must carry no local managed bytes.
    raw = service.preview_images.repository.get_asset(source["id"], "ws")
    assert raw is not None
    assert raw["managed_path"] == ""
    assert raw["source_url"] == ""


def test_v2_projection_keeps_qc_failed_review_flag(tmp_path: Path) -> None:
    """V2 投影必须透出详情图「质检未通过」状态。

    详情图两次质检都不过时两张候选都会保留，原生成资产行上写着
    ``text_review_status=qc_failed``。但 V2 预检资产是从无字节 proxy 行拼装的，
    proxy 不复制这两个字段，导致预检页没有红色提醒。这里锁住投影层的合并逻辑。
    """
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    media = GeneratedMedia(
        stage="detail_image",
        content=_jpeg("blue"),
        content_type="image/jpeg",
        suffix=".jpg",
        provider="ai-photo",
        model="test-model",
        reference_count=1,
        review_status="qc_failed",
        review_reason="AI 质检未通过，请人工复核",
    )
    asset = service.preview_images.register_generated(
        task_id=task_id,
        product_draft_id=draft_id,
        workspace_id="ws",
        media=media,
    )
    projected = service.preview_images.project_item_images(
        task_id=task_id,
        product_draft_id=draft_id,
        result={
            "detail_image_paths": [asset["preview_url"]],
            "image_manifest_v2": {"detail_asset_ids": [asset["media_asset_id"]]},
        },
        saved={},
        workspace_id="ws",
        media_contract_version=2,
    )
    detail = next(
        item
        for item in projected["assets"]
        if item["media_asset_id"] == asset["media_asset_id"]
    )
    assert detail["text_review_status"] == "qc_failed"
    assert detail["text_review_reason"] == "AI 质检未通过，请人工复核"
    # 轮播准入要靠这个查询按 URL 取回质检状态：qc_failed 不得进轮播。
    assert (
        service.preview_images.review_status_for_preview_url(
            asset["preview_url"], "ws"
        )
        == "qc_failed"
    )
    assert (
        service.preview_images.review_status_for_preview_url(
            "https://example.com/not-a-preview.jpg", "ws"
        )
        == ""
    )


def test_marketing_rejected_candidates_project_to_library_only(tmp_path: Path) -> None:
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    asset = service.preview_images.register_generated(
        task_id=task_id,
        product_draft_id=draft_id,
        workspace_id="ws",
        media=GeneratedMedia(
            stage="marketing_rejected",
            content=_jpeg("orange"),
            content_type="image/jpeg",
            suffix=".jpg",
            provider="ai-photo",
            model="test-model",
            reference_count=1,
            review_status="qc_failed",
            review_reason="handle structure mismatch",
            library_only=True,
        ),
    )
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    manifest = preview["image_manifest"]
    proxy = next(item for item in preview["assets"] if item["media_asset_id"] == asset["media_asset_id"])
    assert proxy["id"] in manifest["library_asset_ids"]
    assert proxy["id"] not in manifest["carousel_asset_ids"]
    assert proxy["text_review_status"] == "qc_failed"
    assert proxy["text_review_reason"] == "handle structure mismatch"


def test_same_image_passed_recheck_clears_previous_qc_failure(tmp_path: Path) -> None:
    """同任务同字节复用资产时，明确通过的复检清除旧红标和轮播拦截。"""
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    args = dict(
        stage="detail_image", content=_jpeg("blue"), content_type="image/jpeg",
        suffix=".jpg", provider="ai-photo", model="test-model", reference_count=1,
    )
    failed = service.preview_images.register_generated(
        task_id=task_id, product_draft_id=draft_id, workspace_id="ws",
        media=GeneratedMedia(**args, review_status="qc_failed", review_reason="结构不一致"),
    )
    # 未重新质检的重复注册不能清除失败状态。
    unchanged = service.preview_images.register_generated(
        task_id=task_id, product_draft_id=draft_id, workspace_id="ws",
        media=GeneratedMedia(**args),
    )
    assert unchanged["text_review_status"] == "qc_failed"
    passed = service.preview_images.register_generated(
        task_id=task_id, product_draft_id=draft_id, workspace_id="ws",
        media=GeneratedMedia(**args, review_status="clear"),
    )
    assert passed["id"] == failed["id"]
    assert passed["text_review_status"] == "clear"
    assert passed["text_review_reason"] == ""
    assert service._approved_detail_paths([passed["preview_url"]], "ws") == [passed["preview_url"]]


def test_v2_projection_pending_source_has_no_preview_url(tmp_path: Path) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=False)
    preview = service.task_preview(task_id, workspace_id="ws")
    assets = preview["items"][0]["assets"]
    pending = [x for x in assets if x["bucket"] == "source" and x["media_status"] != "ready"]
    assert pending
    assert all(x["preview_url"] == "" for x in pending)


def test_task_preview_triggers_media_materialization_for_awaiting_assets(
    tmp_path: Path,
) -> None:
    """预览读到「未同步」素材时必须主动拉起物化，否则「等待同步」会永久卡住。"""
    service = ProductProcessingService(
        ProductProcessingRepository(
            create_database(f"sqlite:///{(tmp_path / 'preview-kick.sqlite3').as_posix()}")
        ),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    draft = service.consume_daily_selection_handoffs([_v2_handoff(3)])["drafts"][0]
    task = service.repository.create_task(
        title="kick",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    item = task["items"][0]
    service.repository.finish_task(
        task["id"],
        [
            {
                "item_id": item["id"],
                "status": "completed",
                "reason": "",
                "result": {
                    "product_draft_id": draft["id"],
                    "optimized_title": "Kick product",
                    "description": "DURABLE - Kick.",
                    "skc": "PP-2",
                    "sku": "SKU-2",
                    "source_image_urls": ["https://img.example.com/3/main.jpg"],
                    "source_detail_image_urls": [],
                    "carousel_image_paths": [],
                    "detail_image_paths": [],
                    "product_dimensions": {
                        "length_cm": 1,
                        "width_cm": 1,
                        "height_cm": 1,
                        "weight_g": 1,
                    },
                },
            }
        ],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )
    service.media_assets.public_image_fetcher = lambda url: FetchedPublicImage(
        _jpeg("green"), "image/jpeg", url
    )

    service.task_preview(int(task["id"]), workspace_id="ws")

    # 物化在后台线程执行；等它把 main 素材跑成 ready（文件库支持跨线程连接，
    # 偶发 SQLite 锁冲突时下一轮再读）。
    deadline = time.monotonic() + 5
    statuses: list[str] = []
    while time.monotonic() < deadline:
        try:
            statuses = [
                view["status"]
                for view in service.media_assets.list_draft_media("ws", int(draft["id"]))["main"]
            ]
        except Exception:  # noqa: BLE001 - 并发读写偶发锁冲突，重试即可
            statuses = []
        if statuses and all(status == "ready" for status in statuses):
            break
        time.sleep(0.05)
    assert statuses and all(status == "ready" for status in statuses)


def test_task_preview_preloads_media_and_registers_proxies_in_bulk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检首屏不得逐素材查媒体/逐素材开写事务。"""
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=True)
    media_assets = service.preview_images.media_assets
    assert media_assets is not None
    original_get_asset = media_assets.get_asset
    get_asset_calls: list[str] = []

    def tracked_get_asset(asset_id: str, workspace_id: str):
        get_asset_calls.append(str(asset_id))
        return original_get_asset(asset_id, workspace_id)

    monkeypatch.setattr(media_assets, "get_asset", tracked_get_asset)
    proxy_batches: list[int] = []
    original_register_proxies = (
        service.preview_images.register_media_proxies_for_task
    )

    def tracked_register_proxies(**kwargs):
        proxy_batches.append(len(kwargs.get("items") or ()))
        return original_register_proxies(**kwargs)

    monkeypatch.setattr(
        service.preview_images,
        "register_media_proxies_for_task",
        tracked_register_proxies,
    )

    preview = service.task_preview(task_id, workspace_id="ws")

    assert preview["items"][0]["assets"]
    # 绑定/资产/媒体都由 task_preview 批量预载；投影阶段不应再逐个 get_asset。
    assert get_asset_calls == []
    # 整任务只开一次批量注册，一轮就覆盖了 main/gallery/sku/detail。
    assert len(proxy_batches) == 1
    assert proxy_batches[0] >= 4


def test_preview_lazy_media_limit_and_backfill(tmp_path: Path) -> None:
    """首屏只投影前 N 条，其余链接可通过 media 端点按需补齐。"""
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    drafts = [
        service.consume_daily_selection_handoffs([_v2_handoff(index)])["drafts"][0]
        for index in (0, 1, 2)
    ]
    service.media_assets.public_image_fetcher = lambda url: FetchedPublicImage(
        _jpeg("green"), "image/jpeg", url
    )
    service.media_assets.materialize_pending(workspace_id="ws", limit=500)
    task = service.repository.create_task(
        title="lazy",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id="ws",
    )
    results = []
    for item, draft in zip(task["items"], drafts):
        results.append(
            {
                "item_id": item["id"],
                "status": "completed",
                "reason": "",
                "result": {
                    "product_draft_id": draft["id"],
                    "optimized_title": f"Lazy product {draft['id']}",
                    "description": "DURABLE - lazy product.",
                    "source_image_urls": [
                        f"https://img.example.com/{draft['id']}/main.jpg"
                    ],
                    "source_detail_image_urls": [
                        f"https://img.example.com/{draft['id']}/detail.jpg"
                    ],
                    "carousel_image_paths": [],
                    "detail_image_paths": [],
                },
            }
        )
    service.repository.finish_task(
        task["id"],
        results,
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )

    preview = service.task_preview(
        task["id"], workspace_id="ws", item_limit=2, media_limit=1
    )
    assert preview["item_count"] == 3
    assert len(preview["items"]) == 2
    assert preview["has_more"] is True
    assert preview["item_summary"]["total"] == 3
    assert preview["items"][0]["media_loaded"] is True
    assert preview["items"][0]["assets"]
    assert preview["items"][1]["media_loaded"] is False
    assert preview["items"][1]["assets"] == []

    second_draft_id = int(preview["items"][1]["product_draft_id"])
    media = service.task_preview_media(task["id"], [second_draft_id], workspace_id="ws")
    payload = media["items"][str(second_draft_id)]
    assert payload["assets"]
    assert "image_manifest" in payload

    page2 = service.task_preview(
        task["id"], workspace_id="ws", item_limit=2, item_offset=2, media_limit=0
    )
    assert len(page2["items"]) == 1
    assert page2["has_more"] is False
    assert page2["items"][0]["media_loaded"] is False


def _save_manifest(
    service: ProductProcessingService,
    task_id: int,
    preview: dict,
    *,
    manifest: dict,
) -> None:
    service.save_task_preview(
        task_id,
        [
            {
                "product_draft_id": preview["product_draft_id"],
                "expected_preview_revision": preview["preview_revision"],
                "expected_result_version": preview["result_version"],
                "overrides": {"image_manifest_v2": manifest},
            }
        ],
        workspace_id="ws",
    )


def test_promoted_source_is_persisted_but_not_exported_until_selected(tmp_path: Path) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=True)
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    source = next(x for x in preview["assets"] if x["bucket"] == "source")
    _save_manifest(
        service,
        task_id,
        preview,
        manifest={
            "main_asset_id": "",
            "carousel_asset_ids": [],
            "detail_asset_ids": [],
            "library_asset_ids": [source["id"]],
            "semantic_asset_ids": {},
        },
    )
    projected = service.task_preview(task_id, workspace_id="ws")["items"][0]
    assert source["id"] in projected["image_manifest"]["library_asset_ids"]
    assert source["id"] not in projected["image_manifest"]["carousel_asset_ids"]


def test_saved_manifest_from_previous_task_is_ignored_for_same_draft(tmp_path: Path) -> None:
    service, first_task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    first_preview = service.task_preview(first_task_id, workspace_id="ws")["items"][0]
    source = next(asset for asset in first_preview["assets"] if asset["source_kind"] == "gallery")
    _save_manifest(
        service,
        first_task_id,
        first_preview,
        manifest={
            "main_asset_id": source["id"],
            "carousel_asset_ids": [source["id"]],
            "detail_asset_ids": [],
            "library_asset_ids": [source["id"]],
            "semantic_asset_ids": {},
        },
    )

    draft = service.repository.get_draft(draft_id, workspace_id="ws")
    second_task = service.repository.create_task(
        title="projection-retry",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    second_item = second_task["items"][0]
    service.repository.finish_task(
        second_task["id"],
        [{
            "item_id": second_item["id"],
            "status": "completed",
            "reason": "",
            "result": {
                "product_draft_id": draft_id,
                "optimized_title": "Second task product",
                "source_image_urls": ["https://img.example.com/second-main.jpg"],
                "carousel_image_paths": [],
                "detail_image_paths": [],
                "image_manifest_v2": {
                    "main_asset_id": "",
                    "carousel_asset_ids": [],
                    "detail_asset_ids": [],
                    "semantic_asset_ids": {},
                },
            },
        }],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )

    second_preview = service.task_preview(second_task["id"], workspace_id="ws")["items"][0]
    assert second_preview["image_manifest"]["main_asset_id"] != source["id"]
    assert second_preview["image_manifest"]["library_asset_ids"] == []


def test_source_selected_as_main_is_serialized_as_first_carousel_item(tmp_path: Path) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=True)
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    source = next(x for x in preview["assets"] if x["bucket"] == "source")
    _save_manifest(
        service,
        task_id,
        preview,
        manifest={
            "main_asset_id": source["id"],
            "carousel_asset_ids": [],
            "detail_asset_ids": [],
            "library_asset_ids": [source["id"]],
            "semantic_asset_ids": {},
        },
    )
    manifest = service.task_preview(task_id, workspace_id="ws")["items"][0]["image_manifest"]
    assert manifest["main_asset_id"] == source["id"]
    assert manifest["carousel_asset_ids"] == [source["id"]]


def test_source_selected_without_library_is_rejected(tmp_path: Path) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=True)
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    source = next(x for x in preview["assets"] if x["bucket"] == "source")
    with pytest.raises(ProductProcessingValidationError):
        _save_manifest(
            service,
            task_id,
            preview,
            manifest={
                "main_asset_id": source["id"],
                "carousel_asset_ids": [],
                "detail_asset_ids": [],
                "library_asset_ids": [],
                "semantic_asset_ids": {},
            },
        )

def test_pending_source_cannot_be_added_to_library_or_selected_for_export(tmp_path: Path) -> None:
    service, task_id, _draft_id = _seeded_v2_product(tmp_path, materialize=False)
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    source = next(x for x in preview["assets"] if x["bucket"] == "source")
    assert source["media_status"] == "pending"

    with pytest.raises(ProductProcessingValidationError, match="同步完成"):
        _save_manifest(
            service,
            task_id,
            preview,
            manifest={
                "main_asset_id": source["id"],
                "carousel_asset_ids": [source["id"]],
                "detail_asset_ids": [],
                "library_asset_ids": [source["id"]],
                "semantic_asset_ids": {},
            },
        )

    with pytest.raises(PreviewSourceNotReady, match="同步完成"):
        service.preview_images.begin_finalize(
            task_id,
            [{
                "product_draft_id": preview["product_draft_id"],
                "expected_preview_revision": preview["preview_revision"],
                "expected_result_version": preview["result_version"],
                "overrides": {"image_manifest_v2": {
                    "main_asset_id": source["id"],
                    "carousel_asset_ids": [source["id"]],
                    "detail_asset_ids": [],
                    "library_asset_ids": [source["id"]],
                    "semantic_asset_ids": {},
                }},
            }],
            workspace_id="ws",
            launch=False,
        )


def test_same_source_media_preserves_every_bound_source_kind(tmp_path: Path) -> None:
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    main_binding = next(
        binding
        for binding in service.media_assets.list_bindings("ws", product_draft_id=draft_id)
        if binding["role"] == "main"
    )
    service.media_assets.bind_asset(
        workspace_id="ws",
        asset_id=main_binding["asset_id"],
        product_draft_id=draft_id,
        role="gallery",
        sort_order=99,
    )

    assets = service.task_preview(task_id, workspace_id="ws")["items"][0]["assets"]
    same_media = [
        asset
        for asset in assets
        if asset["media_asset_id"] == main_binding["asset_id"]
    ]
    assert {asset["source_kind"] for asset in same_media} == {"main", "gallery"}
    assert len({asset["id"] for asset in same_media}) == 2


def test_saved_legacy_preview_asset_ids_resolve_to_current_v2_proxies(tmp_path: Path) -> None:
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=True)
    # A generated preview asset row (canvas-era writeback style) is NOT the
    # proxy the reloaded V2 pool serves. Its ID must be translated.
    generated = service.preview_images.register_generated(
        task_id=task_id,
        product_draft_id=draft_id,
        workspace_id="ws",
        media=GeneratedMedia(
            stage="grid_image_1", content=_jpeg("blue"), content_type="image/jpeg",
            suffix=".jpg", provider="test", model="test", reference_count=1,
        ),
    )
    legacy_id = generated["id"]
    assert legacy_id != generated["media_asset_id"]

    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    _save_manifest(
        service,
        task_id,
        preview,
        manifest={
            "main_asset_id": legacy_id,
            "carousel_asset_ids": [legacy_id],
            "detail_asset_ids": [legacy_id],
            "library_asset_ids": [legacy_id],
            "semantic_asset_ids": {"carousel.hero": legacy_id},
        },
    )

    reloaded = service.task_preview(task_id, workspace_id="ws")["items"][0]
    manifest = reloaded["image_manifest"]
    assert manifest["main_asset_id"] != legacy_id
    assert manifest["main_asset_id"] in {asset["id"] for asset in reloaded["assets"]}
    assert manifest["carousel_asset_ids"] == [manifest["main_asset_id"]]
    assert manifest["semantic_asset_ids"].get("carousel.hero") == manifest["main_asset_id"]
    proxy = next(
        asset for asset in reloaded["assets"] if asset["id"] == manifest["main_asset_id"]
    )
    assert proxy["media_asset_id"] == generated["media_asset_id"]
    assert proxy["preview_url"]
    assert len(manifest["detail_asset_ids"]) == 1
    assert manifest["detail_asset_ids"][0] == manifest["main_asset_id"]


def test_grid_summary_is_hidden_from_preview_and_material_library(tmp_path: Path) -> None:
    """四宫格拼图只是生成链路的内部传输产物：素材库/预览只给拆好的 4 张轮播图。"""
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=False)
    summary = service.preview_images.register_generated(
        task_id=task_id,
        product_draft_id=draft_id,
        workspace_id="ws",
        media=GeneratedMedia(
            stage="grid_image_summary",
            content=_jpeg("white"),
            content_type="image/jpeg",
            suffix=".jpg",
            provider="local-compose",
            model="pillow",
            reference_count=4,
        ),
    )
    task = service.repository.get_task(task_id, "ws")
    assert task is not None
    item = task["items"][0]
    result = dict(item["result"] or {})
    result["grid_image_summary_path"] = summary["preview_url"]
    service.repository.finish_task(
        task_id,
        [{"item_id": item["id"], "status": "completed", "reason": "", "result": result}],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )

    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    assert all(
        asset["media_asset_id"] != summary["media_asset_id"]
        for asset in preview["assets"]
    )
    assert all(
        summary["preview_url"] not in str(asset.get("preview_url") or "")
        for asset in preview["assets"]
    )


def test_old_task_carousel_bindings_do_not_leak_into_new_task(tmp_path: Path) -> None:
    """旧任务的轮播绑定属于旧产物：新任务素材库里不能再出现它的图为「AI 处理图」。"""
    service, task_id, draft_id = _seeded_v2_product(tmp_path, materialize=False)
    draft = service.repository.get_draft(draft_id, workspace_id="ws")
    assert draft is not None
    previous = service.repository.create_task(
        title="previous",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    generated = service.preview_images.register_generated(
        task_id=int(previous["id"]),
        product_draft_id=draft_id,
        workspace_id="ws",
        media=GeneratedMedia(
            stage="grid_image_1",
            content=_jpeg("blue"),
            content_type="image/jpeg",
            suffix=".jpg",
            provider="test",
            model="test",
            reference_count=1,
        ),
    )
    service.media_assets.bind_asset(
        workspace_id="ws",
        asset_id=generated["media_asset_id"],
        product_draft_id=draft_id,
        task_id=int(previous["id"]),
        role="carousel",
        slot_id="carousel.hero",
        sort_order=0,
    )
    # 模拟旧版本已经为当前任务落下的代理行：仅靠绑定过滤不够，投影也要跳过它。
    service.preview_images.register_media_proxy(
        task_id=task_id,
        product_draft_id=draft_id,
        workspace_id="ws",
        media_asset_id=generated["media_asset_id"],
        origin="generated",
    )

    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    assert all(
        asset["media_asset_id"] != generated["media_asset_id"]
        for asset in preview["assets"]
    )
    # 旧绑定仍在，只是不会被新任务的投影读取。
    bindings = service.media_assets.list_bindings("ws", product_draft_id=draft_id)
    assert any(
        binding["asset_id"] == generated["media_asset_id"]
        and int(binding.get("task_id") or 0) == int(previous["id"])
        for binding in bindings
    )


def _seeded_v1_product(tmp_path: Path) -> tuple[ProductProcessingService, int, int]:
    """手动采集类 v1 草稿：源图只存 result.source_image_urls，无 v2 远程绑定。"""
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    draft = service.repository.create_draft(
        {
            "workspace_id": "ws",
            "source_type": "web_manual_capture",
            "title": "v1 source pool product",
            "image_url": "https://img.example.com/main.jpg",
        }
    )
    assert draft["media_contract_version"] == 1
    task = service.repository.create_task(
        title="v1-source-pool",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="ws",
    )
    item = task["items"][0]
    result = {
        "product_draft_id": draft["id"],
        "optimized_title": "v1 source pool title",
        "description": "POINT - v1 source pool product.",
        "skc": "PP-V1",
        "sku": "SKU-V1",
        "source_image_urls": [
            "https://img.example.com/main.jpg",
            "https://img.example.com/gallery.jpg",
            "https://img.example.com/gallery2.jpg",
        ],
        "carousel_image_paths": [],
        "detail_image_paths": [],
        "product_dimensions": {"length_cm": 1, "width_cm": 1, "height_cm": 1, "weight_g": 1},
    }
    service.repository.finish_task(
        task["id"],
        [{"item_id": item["id"], "status": "completed", "reason": "", "result": result}],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="ws",
    )
    return service, int(task["id"]), int(draft["id"])


def test_v1_projection_registers_source_urls_into_source_pool(tmp_path: Path) -> None:
    """v1 草稿（手动采集）即使源图不进轮播/详情，预检源池也必须展示原图。"""
    service, task_id, _draft_id = _seeded_v1_product(tmp_path)
    preview = service.task_preview(task_id, workspace_id="ws")["items"][0]
    sources = [asset for asset in preview["assets"] if asset["bucket"] == "source"]
    assert len(sources) == 3, [asset["bucket"] for asset in preview["assets"]]
    assert next(asset for asset in sources if asset["source_kind"] == "main")["preview_url"] == "https://img.example.com/main.jpg"
    gallery_urls = {
        asset["preview_url"] for asset in sources if asset["source_kind"] == "gallery"
    }
    assert gallery_urls == {
        "https://img.example.com/gallery.jpg",
        "https://img.example.com/gallery2.jpg",
    }
    assert all(asset["origin"] == "source" for asset in sources)
