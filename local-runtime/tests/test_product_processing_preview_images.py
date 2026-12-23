from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from openpyxl import load_workbook
from sqlalchemy import inspect
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wh_local.modules.product_processing.domain.preview_images import (
    PreviewImageManifest,
    replace_carousel_slot,
)
from wh_local.data_collection.public_image_fetch import FetchedPublicImage
from wh_local.modules.product_processing import preview_image_service as preview_module
from wh_local.modules.product_processing.preview_image_service import (
    PreviewExportInvalid,
    PreviewImageService,
)
from wh_local.modules.product_processing.infrastructure.orm import ProductDraftRow
from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.media import GeneratedMedia
from wh_local.modules.product_processing.infrastructure.preview_image_orm import (
    PreviewFinalizeRunRow,
    PreviewImageAssetRow,
    PreviewImagePublicationRow,
)
from wh_local.modules.product_processing.infrastructure.preview_image_repository import (
    PreviewPublicationConflict,
)
from wh_local.modules.product_processing.infrastructure.repository import ProductProcessingRepository
from wh_local.modules.product_processing import service as service_module
from wh_local.modules.product_processing.service import ProductProcessingService
from wh_local.modules.product_processing.api.router import create_product_processing_router


def _jpeg(color: str = "red") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (800, 800), color).save(buffer, format="JPEG", quality=94)
    return buffer.getvalue()


def _finished_service(tmp_path: Path) -> tuple[ProductProcessingService, dict, int]:
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    draft, _ = service.create_draft(
        {"source_type": "manual", "title": "Source", "product_name": "Source", "skc": "S-1"},
        workspace_id="workspace-a",
    )
    task = service.repository.create_task(
        title="preview",
        preflight_only=False,
        settings={},
        drafts=[draft],
        idempotency_key=None,
        workspace_id="workspace-a",
    )
    item = task["items"][0]
    result = {
        "product_draft_id": draft["id"],
        "optimized_title": "Final Product Title",
        "description": "DURABLE - Product description.",
        "skc": "S-1",
        "sku": "SKU-1",
        "category_path": "Home",
        "source_image_urls": [],
        "carousel_image_paths": [],
        "detail_image_paths": [],
        "product_dimensions": {"length_cm": 10, "width_cm": 8, "height_cm": 6, "weight_g": 100},
        "stock": 1,
    }
    finished = service.repository.finish_task(
        task["id"],
        [{"item_id": item["id"], "status": "completed", "reason": "", "result": result}],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="workspace-a",
    )
    return service, finished, int(draft["id"])


def test_manifest_preserves_empty_lists_and_semantic_slot_after_reorder() -> None:
    manifest = PreviewImageManifest.from_value(
        {
            "main_asset_id": "a",
            "carousel_asset_ids": ["a", "dimension", "b"],
            "detail_asset_ids": [],
            "semantic_asset_ids": {"carousel.dimension_background": "dimension"},
        }
    )
    changed = replace_carousel_slot(manifest, "carousel.dimension_background", "new")
    assert changed.carousel_asset_ids == ("a", "new", "b")
    assert changed.semantic_asset_ids["carousel.dimension_background"] == "new"
    assert changed.as_dict()["detail_asset_ids"] == []


def test_manifest_uses_first_carousel_asset_as_its_only_main() -> None:
    manifest = PreviewImageManifest.from_value({
        "main_asset_id": "old-main",
        "carousel_asset_ids": ["b", "a", "b"],
        "library_asset_ids": ["source-1", "source-1"],
        "semantic_asset_ids": {"carousel.hero": "old-main", "carousel.detail": "gone"},
    })
    assert manifest.main_asset_id == "b"
    assert manifest.carousel_asset_ids == ("b", "a")
    assert manifest.library_asset_ids == ("source-1",)
    assert manifest.semantic_asset_ids == {"carousel.hero": "b"}


def test_manifest_promotes_lone_main_to_first_carousel_item() -> None:
    manifest = PreviewImageManifest.from_value({"main_asset_id": "only-main"})
    assert manifest.carousel_asset_ids == ("only-main",)
    assert manifest.main_asset_id == "only-main"


def test_schema_and_workspace_asset_boundaries(tmp_path: Path) -> None:
    database = create_database(f"sqlite:///{(tmp_path / 'preview.sqlite3').as_posix()}")
    assert {
        "product_processing_preview_image_assets",
        "product_processing_preview_publications",
        "product_processing_preview_finalize_runs",
    }.issubset(set(inspect(database.engine).get_table_names()))
    assert "access_token" in {
        column["name"]
        for column in inspect(database.engine).get_columns(
            "product_processing_preview_image_assets"
        )
    }
    database.dispose()


def test_source_main_fallback_uses_result_then_draft_sources() -> None:
    class _Repository:
        def get_draft(self, draft_id: int, workspace_id: str) -> dict:
            return {
                "id": draft_id,
                "image_url": "https://img.alicdn.com/main.jpg",
                "raw_payload": {
                    "source_image_urls": [
                        "https://img.alicdn.com/second.jpg",
                        "https://img.alicdn.com/third.jpg",
                    ]
                },
            }

    service = object.__new__(PreviewImageService)
    service.product_repository = _Repository()

    # 任务结果里的来源图优先
    assert service._source_main_fallback(
        7,
        {"source_image_urls": ["https://img.alicdn.com/first.jpg"]},
        "workspace-a",
    ) == "https://img.alicdn.com/first.jpg"
    # 结果缺失时回退草稿主图
    assert service._source_main_fallback(7, {}, "workspace-a") == (
        "https://img.alicdn.com/main.jpg"
    )
    # 草稿主图缺失时回退 raw_payload 来源图
    class _DraftOnlyRaw:
        def get_draft(self, draft_id: int, workspace_id: str) -> dict:
            return {"id": draft_id, "image_url": "", "raw_payload": {"source_image_urls": ["https://img.alicdn.com/raw.jpg"]}}

    service.product_repository = _DraftOnlyRaw()
    assert service._source_main_fallback(7, {}, "workspace-a") == (
        "https://img.alicdn.com/raw.jpg"
    )
    # 私有/不安全 URL 拒绝，返回空串（由调用方按无主图处理）
    class _PrivateRepo:
        def get_draft(self, draft_id: int, workspace_id: str) -> dict:
            return {"id": draft_id, "image_url": "http://localhost/main.jpg", "raw_payload": {}}

    service.product_repository = _PrivateRepo()
    assert service._source_main_fallback(7, {}, "workspace-a") == ""


def test_upload_and_generated_projection_are_local_and_keep_asset_identity(tmp_path: Path) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    content = _jpeg()
    uploaded = service.register_preview_upload(
        task["id"],
        draft_id,
        content,
        "item.jpg",
        "image/jpeg",
        workspace_id="workspace-a",
    )
    assert uploaded["preview_url"].startswith("/api/product-processing/preview/assets/")
    assert uploaded["publication_status"] == "local"

    media = GeneratedMedia(
        stage="grid_image_1",
        content=_jpeg("blue"),
        content_type="image/jpeg",
        suffix=".jpg",
        provider="test",
        model="test",
        reference_count=1,
    )
    generated = service.preview_images.register_generated(
        task_id=task["id"],
        product_draft_id=draft_id,
        workspace_id="workspace-a",
        media=media,
    )
    projected = service.preview_images.project_item_images(
        task_id=task["id"],
        product_draft_id=draft_id,
        result={
            "optimized_title": "Title",
            "carousel_image_paths": [generated["preview_url"]],
            "detail_image_paths": [],
        },
        saved={},
        workspace_id="workspace-a",
    )
    assert projected["image_manifest"]["carousel_asset_ids"] == [generated["id"]]
    assert projected["image_manifest"]["main_asset_id"] == generated["id"]


def test_task_preview_exposes_each_draft_media_contract_version(tmp_path: Path) -> None:
    service, task, _draft_id = _finished_service(tmp_path)

    preview = service.task_preview(task["id"], workspace_id="workspace-a")

    assert preview["items"][0]["media_contract_version"] == 1


def test_source_detail_library_images_are_not_projected_as_detail_images(tmp_path: Path) -> None:
    """供应商详情图不能顶替商品详情图（任务 56 的 12 张中文广告图问题）。

    来源图入库时同样绑定 ``role=detail``；当任务没有生成详情图时，预检的
    「详情图为空时按 role 回退」会把这些原始素材顶到详情图区，导致英文 listing
    里出现中文店铺广告图。回退必须只认 processed（生成/上传）资产。
    """
    service, task, draft_id = _finished_service(tmp_path)
    media_assets = service.preview_images.media_assets
    assert media_assets is not None
    source = media_assets.register_remote_asset(
        "workspace-a", "https://img.alicdn.com/detail-1.jpg"
    )
    media_assets.bind_asset(
        workspace_id="workspace-a",
        asset_id=str(source["id"]),
        product_draft_id=draft_id,
        role="detail",
        sort_order=0,
        task_id=task["id"],
    )

    projected = service.preview_images.project_item_images(
        task_id=task["id"],
        product_draft_id=draft_id,
        result={
            "optimized_title": "Title",
            "carousel_image_paths": [],
            "detail_image_paths": [],
        },
        saved={},
        workspace_id="workspace-a",
    )

    assert projected["image_manifest"]["detail_asset_ids"] == []
    assert projected["detail_images"] == []
    # 来源素材本身仍保留（只是不再顶替详情图）
    assert media_assets.get_asset(str(source["id"]), "workspace-a") is not None


def test_finalize_snapshot_replay_tolerates_request_metadata_drift(tmp_path: Path) -> None:
    """同一份导出快照换一个幂等键重试时必须返回已有 run。

    请求哈希里含 expected_preview_revision 等 CAS 元数据，客户端或服务端字段升级后
    同一份内容会算出不同哈希；如果据此 409，用户重新加载（重新算键）也会永远卡住。
    """
    service, task, draft_id = _finished_service(tmp_path)
    repository = service.preview_images.repository
    snapshot = [{"product_draft_id": draft_id}]
    first = repository.create_finalize_run(
        workspace_id="workspace-a",
        task_id=task["id"],
        snapshot=snapshot,
        request_hash="a" * 64,
        idempotency_key="finalize-drift-1",
    )
    repeated = repository.create_finalize_run(
        workspace_id="workspace-a",
        task_id=task["id"],
        snapshot=snapshot,
        request_hash="b" * 64,
        idempotency_key="finalize-drift-2",
    )
    assert repeated["id"] == first["id"]


def test_user_acceptance_persists_for_selected_qc_failed_library_asset(tmp_path: Path) -> None:
    from wh_local.modules.product_processing.infrastructure.orm import ProductDraftRow

    service, task, draft_id = _finished_service(tmp_path)
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft_id).media_contract_version = 2
    rejected = service.preview_images.register_generated(
        task_id=task["id"],
        product_draft_id=draft_id,
        workspace_id="workspace-a",
        media=GeneratedMedia(
            stage="marketing_rejected",
            content=_jpeg("orange"),
            content_type="image/jpeg",
            suffix=".jpg",
            provider="ai-photo",
            model="studio-fusion",
            reference_count=1,
            review_status="qc_failed",
            review_reason="product part mismatch",
            library_only=True,
        ),
    )
    item = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    rejected_asset = next(
        asset for asset in item["assets"]
        if asset["text_review_status"] == "qc_failed"
    )
    manifest = {
        **item["image_manifest"],
        "main_asset_id": rejected_asset["id"],
        "carousel_asset_ids": [rejected_asset["id"]],
        "semantic_asset_ids": {"carousel.hero": rejected_asset["id"]},
    }
    saved = service.save_task_preview(
        task["id"],
        [{
            "product_draft_id": draft_id,
            "expected_preview_revision": item["preview_revision"],
            "expected_result_version": item["result_version"],
            "overrides": {
                "title": item["title"],
                "description": item["description"],
                "core_fields": item["core_fields"],
                "image_manifest_v2": manifest,
                "qc_user_accepted_asset_ids": [rejected_asset["id"]],
            },
        }],
        workspace_id="workspace-a",
    )

    assert saved["saved_count"] == 1
    refreshed = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    accepted = next(asset for asset in refreshed["assets"] if asset["id"] == rejected_asset["id"])
    assert accepted["qc_user_accepted"] is True
    assert accepted["qc_user_accepted_at"]
    assert accepted["text_review_status"] == "qc_failed"
    assert accepted["text_review_reason"] == "product part mismatch"


@pytest.mark.parametrize("operation", ["save", "finalize"])
@pytest.mark.parametrize(
    ("acceptance_mode", "expected_media_ids"),
    [
        ("revoke", []),
        ("subset", ["kept"]),
        ("repeat", ["kept", "other"]),
        ("omitted", ["kept", "other"]),
        ("unselected", []),
        ("omitted_after_qc_clear", ["kept"]),
    ],
)
def test_qc_acceptance_desired_set_for_save_and_finalize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    acceptance_mode: str,
    expected_media_ids: list[str],
) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    item = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    repository = service.preview_images.repository
    assets = repository.register_assets([
        {
            "workspace_id": "workspace-a",
            "task_id": task["id"],
            "product_draft_id": draft_id,
            "origin": "generated",
            "identity_hash": hashlib.sha256(name.encode()).hexdigest(),
            "media_asset_id": media_id,
        }
        for name, media_id in [
            ("original", "kept"),
            ("proxy", "kept"),
            ("other", "other"),
            ("unselected", "unselected"),
            ("clear", "clear"),
        ]
    ])
    original, proxy, other, unselected, clear = assets
    with service.repository.database.sessions.begin() as session:
        for asset in (original, other, unselected):
            session.get(PreviewImageAssetRow, asset["id"]).text_review_status = "qc_failed"

    first_time = "2026-12-20T10:00:00+00:00"
    monkeypatch.setattr(
        "wh_local.modules.product_processing.infrastructure.preview_image_repository.utc_now",
        lambda: first_time,
    )
    entry = {
        "product_draft_id": draft_id,
        "expected_preview_revision": item["preview_revision"],
        "expected_result_version": item["result_version"],
        "overrides": {
            "image_manifest_v2": {
                "carousel_asset_ids": [original["id"], other["id"], unselected["id"]],
                "library_asset_ids": [asset["id"] for asset in assets],
            },
            "qc_user_accepted_asset_ids": [original["id"], other["id"], unselected["id"]],
        },
    }
    initial = repository.save_preview_manifests(
        task["id"], [entry], workspace_id="workspace-a"
    )[0]
    assert initial["overrides"]["qc_user_acceptances"] == [
        {"media_asset_id": media_id, "confirmed_at": first_time}
        for media_id in ("kept", "other", "unselected")
    ]
    entry["expected_preview_revision"] = initial["preview_revision"]
    entry["overrides"]["image_manifest_v2"]["carousel_asset_ids"] = [
        proxy["id"], other["id"], clear["id"]
    ]
    if acceptance_mode.startswith("omitted"):
        entry["overrides"].pop("qc_user_accepted_asset_ids")
    else:
        entry["overrides"]["qc_user_accepted_asset_ids"] = {
            "revoke": [],
            "subset": [proxy["id"]],
            "repeat": [proxy["id"], other["id"]],
            "unselected": [unselected["id"], original["id"], clear["id"], "unknown"],
        }[acceptance_mode]
    if acceptance_mode == "omitted_after_qc_clear":
        with service.repository.database.sessions.begin() as session:
            session.get(PreviewImageAssetRow, other["id"]).text_review_status = "clear"
    monkeypatch.setattr(
        "wh_local.modules.product_processing.infrastructure.preview_image_repository.utc_now",
        lambda: "2026-12-21T10:00:00+00:00",
    )

    if operation == "save":
        saved = repository.save_preview_manifests(
            task["id"], [entry], workspace_id="workspace-a"
        )[0]
    else:
        run = service.preview_images.begin_finalize(
            task["id"], [entry], workspace_id="workspace-a", launch=False
        )
        saved = run["saved_items"][0]
        snapshot = repository.get_finalize_run(run["id"], "workspace-a")["snapshot"][0]
        assert saved == {
            key: snapshot[key]
            for key in ("product_draft_id", "preview_revision", "result_version", "overrides", "manifest")
        }
        replayed = service.preview_images.begin_finalize(
            task["id"], [entry], workspace_id="workspace-a", launch=False
        )
        assert replayed == run
        assert service.preview_images.get_finalize(run["id"], workspace_id="workspace-a") == run
    expected = [
        {"media_asset_id": media_id, "confirmed_at": first_time}
        for media_id in expected_media_ids
    ]
    assert saved["overrides"]["qc_user_acceptances"] == expected
    assert "qc_user_accepted_asset_ids" not in saved["overrides"]
    with service.repository.database.sessions() as session:
        persisted = json.loads(session.get(ProductDraftRow, draft_id).preview_overrides_json)
    assert persisted["qc_user_acceptances"] == expected


def test_finalize_publishes_only_retained_assets_and_replays_idempotently(tmp_path: Path) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    retained = service.register_preview_upload(
        task["id"], draft_id, _jpeg("green"), "kept.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    removed = service.register_preview_upload(
        task["id"], draft_id, _jpeg("yellow"), "removed.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    calls: list[str] = []

    def publisher(content: bytes, _content_type: str, _suffix: str, digest: str, _workspace: str) -> str:
        assert hashlib.sha256(content).hexdigest() == digest
        calls.append(digest)
        return f"https://bucket.cos.test/preview/{digest}.jpg"

    service.preview_images.publisher = publisher
    service.preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    items = [
        {
            "product_draft_id": draft_id,
            "expected_preview_revision": preview["preview_revision"],
            "expected_result_version": preview["result_version"],
            "overrides": {
                "title": preview["title"],
                "description": preview["description"],
                "core_fields": preview["core_fields"],
                "image_manifest_v2": {
                    "main_asset_id": retained["id"],
                    "carousel_asset_ids": [retained["id"]],
                    "detail_asset_ids": [],
                    "semantic_asset_ids": {"carousel.hero": retained["id"]},
                },
            },
        }
    ]
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="finalize-1", launch=False
    )
    repeated = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="finalize-1", launch=False
    )
    assert repeated == started
    saved = started["saved_items"][0]
    snapshot = service.preview_images.repository.get_finalize_run(started["id"], "workspace-a")["snapshot"][0]
    assert saved == {
        key: snapshot[key]
        for key in ("product_draft_id", "preview_revision", "result_version", "overrides", "manifest")
    }
    assert saved["product_draft_id"] == draft_id
    assert saved["preview_revision"] == preview["preview_revision"] + 1
    assert saved["result_version"] == preview["result_version"]
    assert saved["overrides"]["image_manifest_v2"]["task_id"] == task["id"]
    assert saved["manifest"] == PreviewImageManifest.from_value(items[0]["overrides"]["image_manifest_v2"]).as_dict()
    assert "task_id" not in items[0]["overrides"]["image_manifest_v2"]
    assert service.preview_images.get_finalize(started["id"], workspace_id="workspace-a") == started
    completed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")
    assert completed["status"] == "completed", completed["errors"]
    assert completed["workbook_ready"] is True
    assert len(calls) == 1
    removed_row = service.preview_images.repository.get_asset(removed["id"], "workspace-a")
    assert removed_row is not None and removed_row["availability"] == "local"
    workbook = service.preview_images.finalize_download_path(
        started["id"], task["id"], workspace_id="workspace-a"
    )
    assert workbook.is_file()
    assert workbook.name != f"dxm_import_task_{task['id']}_final.xlsx"
    assert completed["saved_items"] == started["saved_items"]
    service.preview_images.save_preview(
        task["id"], [{
            "product_draft_id": draft_id,
            "expected_preview_revision": saved["preview_revision"],
            "overrides": {**saved["overrides"], "title": "Edited after finalization"},
        }], workspace_id="workspace-a",
    )
    for _ in range(2):
        assert service.preview_images.get_finalize(started["id"], workspace_id="workspace-a") == completed
    replayed = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="finalize-1", launch=False
    )
    assert replayed == completed
    assert len(calls) == 1


def test_finalize_uses_existing_static_image_host_when_cos_is_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final export must keep working through the existing /pp-media host.

    The deferred-finalization flow stores images locally first.  A configured
    static image host therefore replaces COS for final-publication when COS is
    deliberately not configured; it must not be rejected at request time.
    """
    # Ensure this test exercises the static-host branch even on machines whose
    # project already carries a COS credential file. 明文（cos.local.json）与
    # 安装包下发的加密副本（cos.enc）都要隔离，否则本地只要有其中一个，
    # COS 就会被判定为已配置，静态图床分支根本不会执行。
    for name in ("WH_COS_BUCKET", "WH_COS_REGION", "WH_COS_SECRET_ID", "WH_COS_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(service_module, "_cos_local_config_paths", lambda: [])
    monkeypatch.setattr(service_module, "_cos_enc_config_paths", lambda: [])
    monkeypatch.setenv("WH_MEDIA_BASE_URL", "https://images.example.test")
    service, task, draft_id = _finished_service(tmp_path)
    content = _jpeg("green")
    retained = service.register_preview_upload(
        task["id"], draft_id, content, "kept.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    monkeypatch.setattr(service.preview_images, "_launch", lambda *_args, **_kwargs: False)
    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    items = [
        {
            "product_draft_id": draft_id,
            "expected_preview_revision": preview["preview_revision"],
            "expected_result_version": preview["result_version"],
            "overrides": {
                "title": preview["title"],
                "description": preview["description"],
                "core_fields": preview["core_fields"],
                "image_manifest_v2": {
                    "main_asset_id": retained["id"],
                    "carousel_asset_ids": [retained["id"]],
                    "detail_asset_ids": [],
                    "semantic_asset_ids": {"carousel.hero": retained["id"]},
                },
            },
        }
    ]

    started = service.begin_preview_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="static-host"
    )
    completed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")

    assert completed["status"] == "completed", completed["errors"]
    digest = hashlib.sha256(content).hexdigest()
    publication = service.preview_images.repository.get_publication("workspace-a", digest)
    assert publication is not None
    assert publication["public_url"].startswith(
        "https://images.example.test/pp-media/preview-assets/"
    )


def test_static_image_host_reads_the_existing_system_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WH_MEDIA_BASE_URL", raising=False)
    monkeypatch.setattr(
        service_module,
        "resolve_ai_provider",
        lambda: {"_sys_updates": {"public_base_url": "https://images.example.test/base/"}},
    )

    assert service_module._media_public_base_url() == "https://images.example.test/base"


def test_publication_and_finalize_leases_fence_late_workers(tmp_path: Path) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    asset = service.register_preview_upload(
        task["id"], draft_id, _jpeg("orange"), "lease.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    repository = service.preview_images.repository
    stored_asset = repository.get_asset(asset["id"], "workspace-a")
    assert stored_asset is not None
    digest = str(stored_asset["content_hash"])

    first_publication = repository.claim_publication(
        "workspace-a",
        digest,
        content_type="image/jpeg",
        byte_size=int(stored_asset["byte_size"]),
    )
    with repository.database.sessions.begin() as session:
        row = session.get(PreviewImagePublicationRow, ("workspace-a", digest))
        assert row is not None
        row.claimed_at = "2000-01-01T00:00:00+00:00"
    second_publication = repository.claim_publication(
        "workspace-a",
        digest,
        content_type="image/jpeg",
        byte_size=int(stored_asset["byte_size"]),
    )
    with pytest.raises(PreviewPublicationConflict, match="claim changed"):
        repository.mark_publication_succeeded(
            "workspace-a",
            digest,
            str(first_publication["claim_token"]),
            f"https://bucket.cos.test/preview/{digest}.jpg",
        )
    published = repository.mark_publication_succeeded(
        "workspace-a",
        digest,
        str(second_publication["claim_token"]),
        f"https://bucket.cos.test/preview/{digest}.jpg",
    )
    assert published["status"] == "published"

    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    items = [
        {
            "product_draft_id": draft_id,
            "expected_preview_revision": preview["preview_revision"],
            "expected_result_version": preview["result_version"],
            "overrides": {
                "title": preview["title"],
                "description": preview["description"],
                "core_fields": preview["core_fields"],
                "image_manifest_v2": {
                    "main_asset_id": asset["id"],
                    "carousel_asset_ids": [asset["id"]],
                    "detail_asset_ids": [],
                    "semantic_asset_ids": {"carousel.hero": asset["id"]},
                },
            },
        }
    ]
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="lease-finalize", launch=False
    )
    first_finalize = repository.claim_finalize_run(started["id"], "workspace-a")
    with repository.database.sessions.begin() as session:
        row = session.get(PreviewFinalizeRunRow, started["id"])
        assert row is not None
        row.claimed_at = "2000-01-01T00:00:00+00:00"
    second_finalize = repository.claim_finalize_run(started["id"], "workspace-a")
    with pytest.raises(PreviewPublicationConflict, match="claim changed"):
        repository.mark_finalize_failed(
            started["id"],
            "workspace-a",
            str(first_finalize["claim_token"]),
            [{"code": "late_worker", "message": "late"}],
        )
    failed = repository.mark_finalize_failed(
        started["id"],
        "workspace-a",
        str(second_finalize["claim_token"]),
        [{"code": "expected", "message": "expected"}],
    )
    assert failed["status"] == "publish_failed"


def test_finalize_snapshot_becomes_stale_when_task_item_result_changes(tmp_path: Path) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    asset = service.register_preview_upload(
        task["id"], draft_id, _jpeg("cyan"), "version.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    items = [
        {
            "product_draft_id": draft_id,
            "expected_preview_revision": preview["preview_revision"],
            "expected_result_version": preview["result_version"],
            "overrides": {
                "title": preview["title"],
                "description": preview["description"],
                "core_fields": preview["core_fields"],
                "image_manifest_v2": {
                    "main_asset_id": asset["id"],
                    "carousel_asset_ids": [asset["id"]],
                    "detail_asset_ids": [],
                    "semantic_asset_ids": {"carousel.hero": asset["id"]},
                },
            },
        }
    ]
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="result-version", launch=False
    )
    claimed = service.preview_images.repository.claim_finalize_run(started["id"], "workspace-a")
    current = service.repository.get_task(task["id"], "workspace-a")
    item = current["items"][0]
    changed_result = {**item["result"], "optimized_title": "Changed After Review"}
    service.repository.update_item_progress(
        task["id"],
        item["id"],
        status="completed",
        result=changed_result,
        workspace_id="workspace-a",
    )

    completed = service.preview_images.repository.mark_finalize_completed(
        started["id"],
        "workspace-a",
        str(claimed["claim_token"]),
        workbook_path=str(tmp_path / "must-not-be-used.xlsx"),
        row_count=1,
        product_count=1,
        snapshot=claimed["snapshot"],
    )

    assert completed["status"] == "stale"
    assert completed["workbook_ready"] is False


def test_startup_requeues_interrupted_finalize_and_releases_publication_lease(
    tmp_path: Path, monkeypatch
) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    asset = service.register_preview_upload(
        task["id"], draft_id, _jpeg("magenta"), "restart.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    started = service.preview_images.begin_finalize(
        task["id"],
        [
            {
                "product_draft_id": draft_id,
                "expected_preview_revision": preview["preview_revision"],
                "expected_result_version": preview["result_version"],
                "overrides": {
                    "title": preview["title"],
                    "description": preview["description"],
                    "core_fields": preview["core_fields"],
                    "image_manifest_v2": {
                        "main_asset_id": asset["id"],
                        "carousel_asset_ids": [asset["id"]],
                        "detail_asset_ids": [],
                        "semantic_asset_ids": {"carousel.hero": asset["id"]},
                    },
                },
            }
        ],
        workspace_id="workspace-a",
        idempotency_key="restart-finalize",
        launch=False,
    )
    repository = service.preview_images.repository
    repository.claim_finalize_run(started["id"], "workspace-a")
    stored_asset = repository.get_asset(asset["id"], "workspace-a")
    digest = str(stored_asset["content_hash"])
    repository.claim_publication(
        "workspace-a",
        digest,
        content_type=str(stored_asset["content_type"]),
        byte_size=int(stored_asset["byte_size"]),
    )
    # 恢复是租约式的：只有 claim 租约真正过期（上次进程已中断）才会被复位。
    # 这里把 finalize run 与 publication 的 claim 时间戳回拨到远古来模拟断线。
    with repository.database.sessions.begin() as session:
        run_row = session.get(PreviewFinalizeRunRow, started["id"])
        assert run_row is not None
        run_row.claimed_at = "2000-01-01T00:00:00+00:00"
        publication_row = session.get(PreviewImagePublicationRow, ("workspace-a", digest))
        assert publication_row is not None
        publication_row.claimed_at = "2000-01-01T00:00:00+00:00"
    launched: list[tuple[str, str]] = []
    monkeypatch.setattr(
        service.preview_images,
        "_launch",
        lambda run_id, workspace_id: launched.append((run_id, workspace_id)) or True,
    )

    recovered = service.preview_images.recover_background_work()

    run = repository.get_finalize_run(started["id"], "workspace-a")
    publication = repository.get_publication("workspace-a", digest)
    recovered_asset = repository.get_asset(asset["id"], "workspace-a")
    assert recovered == {"queued": 1, "launched": 1}
    assert launched == [(started["id"], "workspace-a")]
    assert run["status"] == "queued" and run["claim_token"] == ""
    assert publication["status"] == "publish_failed" and publication["claim_token"] == ""
    assert recovered_asset["availability"] == "local"


@pytest.mark.parametrize("operation", ["save", "finalize"])
@pytest.mark.parametrize("acceptances", [None, [], ["selected"]])
def test_preview_api_preserves_omitted_and_explicit_qc_acceptances(tmp_path, monkeypatch, operation, acceptances):
    service, task, draft_id = _finished_service(tmp_path)
    captured = []

    def capture(_task_id, items, **_kwargs):
        captured.extend(items)
        return {"ok": True}

    monkeypatch.setattr(service, "save_task_preview" if operation == "save" else "begin_preview_finalize", capture)
    app = FastAPI()
    app.include_router(create_product_processing_router(service))
    client = TestClient(app)
    overrides = {"title": "Product", "description": "Description", "image_manifest_v2": {}}
    if acceptances is not None:
        overrides["qc_user_accepted_asset_ids"] = acceptances
    payload = {"items": [{"product_draft_id": draft_id, "expected_preview_revision": 0, "overrides": overrides}]}
    path = f"/product-processing/tasks/{task['id']}/preview"
    if operation == "finalize":
        response = client.post(f"{path}/finalize", json=payload, headers={"X-Workspace-ID": "workspace-a"})
    else:
        response = client.patch(path, json=payload, headers={"X-Workspace-ID": "workspace-a"})
    assert response.status_code == (202 if operation == "finalize" else 200), response.text
    assert len(captured) == 1
    assert ("qc_user_accepted_asset_ids" in captured[0]["overrides"]) == (acceptances is not None)
    if acceptances is not None:
        assert captured[0]["overrides"]["qc_user_accepted_asset_ids"] == acceptances


def test_asset_and_finalize_api_are_workspace_scoped_and_never_use_old_upload_route(tmp_path: Path) -> None:
    service, task, draft_id = _finished_service(tmp_path)
    calls: list[str] = []
    service.preview_images.publisher = lambda content, _type, _suffix, digest, _workspace: (
        calls.append(digest) or f"https://bucket.cos.test/preview/{digest}.jpg"
    )
    service.preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    service.engine_status = lambda: {"diagnostics": {"config": {"cos_configured": True}}}  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(create_product_processing_router(service))
    client = TestClient(app)
    headers = {"X-Workspace-ID": "workspace-a"}

    uploaded = client.post(
        f"/product-processing/tasks/{task['id']}/preview/assets",
        data={"draft_id": str(draft_id)},
        files={"image_files": ("item.jpg", _jpeg("purple"), "image/jpeg")},
        headers=headers,
    )
    assert uploaded.status_code == 200
    asset = uploaded.json()["assets"][0]
    assert asset["preview_url"].startswith("/api/product-processing/preview/assets/")
    content_path = asset["preview_url"].removeprefix("/api")
    assert client.get(content_path).status_code == 200
    assert client.get(
        content_path,
        headers={"X-Workspace-ID": "workspace-b"},
    ).status_code == 404
    assert calls == []
    assert client.post(
        f"/product-processing/tasks/{task['id']}/preview/images",
        headers=headers,
    ).status_code == 404

    preview = client.get(
        f"/product-processing/tasks/{task['id']}/preview",
        headers=headers,
    ).json()["items"][0]
    body = {
        "items": [
            {
                "product_draft_id": draft_id,
                "expected_preview_revision": preview["preview_revision"],
                "expected_result_version": preview["result_version"],
                "overrides": {
                    "title": preview["title"],
                    "description": preview["description"],
                    "core_fields": preview["core_fields"],
                    "image_manifest_v2": {
                        "main_asset_id": asset["id"],
                        "carousel_asset_ids": [asset["id"]],
                        "detail_asset_ids": [],
                        "semantic_asset_ids": {"carousel.hero": asset["id"]},
                    },
                },
            }
        ]
    }
    started = client.post(
        f"/product-processing/tasks/{task['id']}/preview/finalize",
        json=body,
        headers={**headers, "Idempotency-Key": "api-finalize-1"},
    )
    assert started.status_code == 202
    assert started.json()["status"] in {"queued", "publishing", "completed"}
    assert client.get(
        f"/product-processing/tasks/{task['id']}/preview/finalize/{started.json()['id']}",
        headers={"X-Workspace-ID": "workspace-b"},
    ).status_code == 404


def test_preview_exclude_removes_item_from_finalize_eligibility(tmp_path: Path) -> None:
    """排除的单条链接不再参与预检列表与最终导出校验，可随时恢复。"""
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    drafts = []
    for index in range(2):
        draft, _ = service.create_draft(
            {
                "source_type": "manual",
                "title": f"Source {index}",
                "product_name": f"Source {index}",
                "skc": f"S-{index}",
            },
            workspace_id="workspace-a",
        )
        drafts.append(draft)
    task = service.repository.create_task(
        title="preview",
        preflight_only=False,
        settings={},
        drafts=drafts,
        idempotency_key=None,
        workspace_id="workspace-a",
    )
    item_results = []
    for item in task["items"]:
        draft = next(value for value in drafts if value["id"] == item["product_draft_id"])
        item_results.append({
            "item_id": item["id"],
            "status": "completed",
            "reason": "",
            "result": {
                "product_draft_id": draft["id"],
                "optimized_title": f"Final {draft['skc']}",
                "description": "DURABLE - Product description.",
                "skc": draft["skc"],
                "sku": f"SKU-{draft['id']}",
                "category_path": "Home",
                "source_image_urls": [],
                "carousel_image_paths": [],
                "detail_image_paths": [],
                "product_dimensions": {"length_cm": 10, "width_cm": 8, "height_cm": 6, "weight_g": 100},
                "stock": 1,
            },
        })
    service.repository.finish_task(
        task["id"],
        item_results,
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="workspace-a",
    )
    draft_ids = sorted(value["id"] for value in drafts)
    keep, excluded = draft_ids

    preview = service.task_preview(task["id"], workspace_id="workspace-a")
    assert {int(item["product_draft_id"]) for item in preview["items"]} == set(draft_ids)
    assert all(item["excluded"] is False for item in preview["items"])

    preview_by_draft = {int(item["product_draft_id"]): item for item in preview["items"]}
    full_items = []
    for draft_id in draft_ids:
        item = preview_by_draft[draft_id]
        full_items.append({
            "product_draft_id": draft_id,
            "expected_preview_revision": item["preview_revision"],
            "expected_result_version": item["result_version"],
            "overrides": {
                "title": item["title"],
                "description": item["description"],
                "core_fields": item["core_fields"],
                "image_manifest_v2": item["image_manifest"],
            },
        })
    old_run = service.preview_images.begin_finalize(
        task["id"], full_items, workspace_id="workspace-a", idempotency_key="old-full", launch=False
    )
    old_snapshot = service.preview_images.repository.get_finalize(
        old_run["id"], workspace_id="workspace-a"
    )["snapshot"]
    assert {entry["product_draft_id"] for entry in old_snapshot} == set(draft_ids)
    # 模拟「删除链接之前创建的旧失败 run」：发布失败、可重试。
    claimed = service.preview_images.repository.claim_finalize_run(old_run["id"], "workspace-a")
    service.preview_images.repository.mark_finalize_failed(
        old_run["id"],
        "workspace-a",
        str(claimed["claim_token"]),
        [{"code": "preview_finalize_failed", "message": "boom"}],
    )

    updated = service.set_preview_item_excluded(task["id"], excluded, workspace_id="workspace-a")
    assert updated["excluded_draft_ids"] == [excluded]
    visible = [item for item in updated["items"] if not item["excluded"]]
    assert {int(item["product_draft_id"]) for item in visible} == {keep}
    assert next(item for item in updated["items"] if int(item["product_draft_id"]) == excluded)["excluded"] is True

    retried = service.preview_images.retry_finalize(old_run["id"], workspace_id="workspace-a", launch=False)
    retried_snapshot = service.preview_images.repository.get_finalize(
        old_run["id"], workspace_id="workspace-a"
    )["snapshot"]
    assert retried["status"] == "queued"
    assert {entry["product_draft_id"] for entry in retried_snapshot} == {keep}

    kept_asset = service.register_preview_upload(
        task["id"], keep, _jpeg("green"), "kept.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    keep_preview = next(item for item in updated["items"] if int(item["product_draft_id"]) == keep)
    items = [{
        "product_draft_id": keep,
        "expected_preview_revision": keep_preview["preview_revision"],
        "expected_result_version": keep_preview["result_version"],
        "overrides": {
            "title": keep_preview["title"],
            "description": keep_preview["description"],
            "core_fields": keep_preview["core_fields"],
            "image_manifest_v2": {
                "main_asset_id": kept_asset["id"],
                "carousel_asset_ids": [kept_asset["id"]],
                "detail_asset_ids": [],
                "semantic_asset_ids": {"carousel.hero": kept_asset["id"]},
            },
        },
    }]
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="exclude-finalize", launch=False
    )
    assert started["status"] == "queued"

    excluded_preview = next(item for item in updated["items"] if int(item["product_draft_id"]) == excluded)
    excluded_items = [{
        "product_draft_id": excluded,
        "expected_preview_revision": excluded_preview["preview_revision"],
        "expected_result_version": excluded_preview["result_version"],
        "overrides": {
            "title": excluded_preview["title"],
            "description": excluded_preview["description"],
            "core_fields": excluded_preview["core_fields"],
            "image_manifest_v2": excluded_preview["image_manifest"],
        },
    }]
    with pytest.raises(ValueError, match="contains drafts that are not exportable"):
        service.preview_images.begin_finalize(
            task["id"], excluded_items, workspace_id="workspace-a", idempotency_key="excluded-only", launch=False
        )

    restored = service.set_preview_item_excluded(task["id"], excluded, excluded=False, workspace_id="workspace-a")
    assert restored["excluded_draft_ids"] == []
    assert {int(item["product_draft_id"]) for item in restored["items"]} == set(draft_ids)


@pytest.mark.parametrize("sku_override", [False, True])
def test_finalize_shared_content_failure_reports_all_assets_and_retry_excludes_products(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sku_override: bool,
) -> None:
    service = ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    drafts = []
    for index in range(3):
        draft, _ = service.create_draft(
            {"source_type": "manual", "title": f"Source {index}", "skc": f"SHARED-{index}"},
            workspace_id="workspace-a",
        )
        drafts.append(draft)
    task = service.repository.create_task(
        title="shared content", preflight_only=False, settings={}, drafts=drafts,
        idempotency_key=None, workspace_id="workspace-a",
    )
    service.repository.finish_task(
        task["id"], [{
            "item_id": item["id"], "status": "completed", "reason": "",
            "result": {
                "product_draft_id": item["product_draft_id"],
                "optimized_title": f"Final {item['product_draft_id']}",
                "description": "DURABLE - Product description.",
                "skc": f"SHARED-{item['product_draft_id']}",
                "sku": f"SKU-{item['product_draft_id']}",
                "category_path": "Home", "source_image_urls": [],
                "carousel_image_paths": [], "detail_image_paths": [], "stock": 1,
                "product_dimensions": {"length_cm": 10, "width_cm": 8, "height_cm": 6, "weight_g": 100},
            },
        } for item in task["items"]],
        output_file="", error_report_file="", video_manifest_file="", workspace_id="workspace-a",
    )
    first, second, kept = [int(draft["id"]) for draft in drafts]
    failed_assets = [
        service.register_preview_upload(
            task["id"], draft_id, _jpeg("red"), "failed.jpg", "image/jpeg", workspace_id="workspace-a",
        )
        for draft_id in (first, second)
    ]
    retained = service.register_preview_upload(
        task["id"], kept, _jpeg("green"), "kept.jpg", "image/jpeg", workspace_id="workspace-a",
    )
    failure_hash = service.preview_images.repository.get_asset(failed_assets[0]["id"], "workspace-a")["content_hash"]
    retained_hash = service.preview_images.repository.get_asset(retained["id"], "workspace-a")["content_hash"]
    calls = []

    def publisher(content, _content_type, _suffix, digest, _workspace):
        assert hashlib.sha256(content).hexdigest() == digest
        calls.append(digest)
        if digest == failure_hash:
            raise ValueError("image publication rejected")
        return f"https://bucket.cos.test/preview/{digest}.jpg"

    monkeypatch.setattr(preview_module.time, "sleep", lambda _seconds: None)
    service.preview_images.publisher = publisher
    service.preview_images.max_publish_workers = 1
    service.preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    preview = service.task_preview(task["id"], workspace_id="workspace-a")
    asset_by_draft = {first: failed_assets[0], second: failed_assets[1], kept: retained}
    items = []
    for item in preview["items"]:
        draft_id = int(item["product_draft_id"])
        asset_id = asset_by_draft[draft_id]["id"]
        overrides = {
            "title": item["title"], "description": item["description"], "core_fields": item["core_fields"],
            "image_manifest_v2": {"carousel_asset_ids": [asset_id]},
        }
        if sku_override and draft_id == second:
            overrides["image_manifest_v2"] = {"carousel_asset_ids": []}
            overrides["variant_image_overrides"] = {f"SKU-{second}": asset_id}
        items.append({
            "product_draft_id": draft_id, "expected_preview_revision": item["preview_revision"],
            "expected_result_version": item["result_version"], "overrides": overrides,
        })
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", launch=False,
    )
    if sku_override:
        snapshot = service.preview_images.repository.get_finalize_run(started["id"], "workspace-a")["snapshot"]
        assert failed_assets[1]["id"] not in next(
            entry for entry in snapshot if entry["product_draft_id"] == second
        )["live_asset_ids"]
    failed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")
    assert failed["status"] == "publish_failed"
    assert failed["failed_count"] == 1
    assert failed["published_count"] == 1
    assert len(failed["errors"]) == 1
    error = failed["errors"][0]
    assert error["content_hash"] == failure_hash
    assert error["code"] == "preview_publish_failed"
    assert error["message"] == "image publication rejected"
    expected_affected = {(asset["id"], draft_id) for asset, draft_id in zip(failed_assets, (first, second))}
    assert len(error["affected_assets"]) == 2
    assert {(asset["asset_id"], asset["product_draft_id"]) for asset in error["affected_assets"]} == expected_affected
    assert (error["asset_id"], error["product_draft_id"]) in expected_affected
    assert calls.count(failure_hash) == preview_module._PUBLISH_FAST_MAX_ATTEMPTS
    assert calls.count(retained_hash) == 1
    persisted = service.preview_images.repository.get_finalize_run(started["id"], "workspace-a")
    assert persisted["errors"] == failed["errors"]
    for _ in range(2):
        assert service.preview_images.get_finalize(started["id"], workspace_id="workspace-a") == failed

    for draft_id in (first, second):
        service.set_preview_item_excluded(task["id"], draft_id, workspace_id="workspace-a")
    retried = service.preview_images.retry_finalize(started["id"], workspace_id="workspace-a", launch=False)
    assert retried["status"] == "queued"
    assert [entry["product_draft_id"] for entry in retried["saved_items"]] == [kept]
    calls_before_retry = list(calls)
    completed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")
    assert completed["status"] == "completed", completed["errors"]
    assert completed["failed_count"] == 0
    assert completed["product_count"] == 1
    assert completed["errors"] == []
    assert calls == calls_before_retry
    assert [entry["product_draft_id"] for entry in completed["saved_items"]] == [kept]


def _retry_service() -> PreviewImageService:
    # 用最小实例直接测 _publish_with_retry，避免依赖完整仓库/资产。
    service = object.__new__(PreviewImageService)
    service.publisher = None
    # _publish_with_retry 现在会调用 self._trusted()，注入一个始终信任的校验器。
    service.trusted_public_url = lambda _value: True
    return service


def test_publish_with_retry_returns_on_first_success(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _retry_service()
    calls: list[int] = []

    def publisher(content: bytes, _ct: str, _suffix: str, digest: str, _workspace: str) -> str:
        calls.append(len(calls) + 1)
        return f"https://bucket.cos.test/preview/{digest}.jpg"

    service.publisher = publisher
    monkeypatch.setattr("wh_local.modules.product_processing.preview_image_service.time.sleep", lambda _s: None)

    url = service._publish_with_retry(b"data", "image/jpeg", ".jpg", "digest-abc", "ws-a")

    assert url == "https://bucket.cos.test/preview/digest-abc.jpg"
    assert calls == [1]


def test_publish_with_retry_recovers_after_transient_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retry_service()
    attempts: list[int] = []

    def publisher(content: bytes, _ct: str, _suffix: str, digest: str, _workspace: str) -> str:
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise ConnectionResetError("远程主机强迫关闭了一个现有的连接")
        return f"https://bucket.cos.test/preview/{digest}.jpg"

    service.publisher = publisher
    slept: list[float] = []
    monkeypatch.setattr(
        "wh_local.modules.product_processing.preview_image_service.time.sleep", lambda s: slept.append(s)
    )

    url = service._publish_with_retry(b"data", "image/jpeg", ".jpg", "digest-abc", "ws-a")

    assert url == "https://bucket.cos.test/preview/digest-abc.jpg"
    assert attempts == [1, 2, 3]
    # 指数退避：第 1 次失败 0.5s，第 2 次失败 1.0s
    assert slept == [0.5, 1.0]


def test_publish_with_retry_raises_last_exception_after_all_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retry_service()
    attempts: list[int] = []

    def publisher(content: bytes, _ct: str, _suffix: str, digest: str, _workspace: str) -> str:
        attempts.append(len(attempts) + 1)
        raise ConnectionResetError(f"boom-{len(attempts)}")

    service.publisher = publisher
    monkeypatch.setattr("wh_local.modules.product_processing.preview_image_service.time.sleep", lambda _s: None)

    with pytest.raises(ConnectionResetError, match="boom-5"):
        service._publish_with_retry(b"data", "image/jpeg", ".jpg", "digest-abc", "ws-a")

    # ConnectionResetError 属于瞬时网络错误，自动重连最多 _PUBLISH_TRANSIENT_MAX_ATTEMPTS 次。
    assert attempts == [1, 2, 3, 4, 5]


def test_publish_with_retry_treats_empty_url_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retry_service()
    attempts: list[int] = []

    def publisher(content: bytes, _ct: str, _suffix: str, digest: str, _workspace: str) -> str:
        attempts.append(len(attempts) + 1)
        return ""

    service.publisher = publisher
    monkeypatch.setattr("wh_local.modules.product_processing.preview_image_service.time.sleep", lambda _s: None)

    with pytest.raises(ValueError, match="empty URL"):
        service._publish_with_retry(b"data", "image/jpeg", ".jpg", "digest-abc", "ws-a")

    # 空 URL 属于业务错误，使用 _PUBLISH_FAST_MAX_ATTEMPTS 快速失败，避免无谓重试。
    assert attempts == [1, 2]


def test_publish_with_retry_logs_each_failure_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = _retry_service()

    def publisher(content: bytes, _ct: str, _suffix: str, digest: str, _workspace: str) -> str:
        raise ConnectionResetError("网络抖动")

    service.publisher = publisher
    monkeypatch.setattr("wh_local.modules.product_processing.preview_image_service.time.sleep", lambda _s: None)

    with caplog.at_level("WARNING", logger="wh_local.modules.product_processing.preview_image_service"):
        with pytest.raises(ConnectionResetError):
            service._publish_with_retry(b"data", "image/jpeg", ".jpg", "digest-abc", "ws-a")

    warnings = [record for record in caplog.records if record.levelno >= 30]
    # ConnectionResetError 属于瞬时网络错误，自动重连重试 _PUBLISH_TRANSIENT_MAX_ATTEMPTS 次。
    assert len(warnings) == 5
    assert all("finalize publish retry" in record.getMessage() for record in warnings)
    assert all(f"attempt={n}/5" in record.getMessage() for n in range(1, 6) for record in [warnings[n - 1]])


def test_export_rows_attributes_each_invalid_draft(tmp_path: Path) -> None:
    """导出前的逐商品校验失败必须带 product_draft_id，且收集完所有失败再抛错。"""
    service, task, draft_id = _finished_service(tmp_path)
    other_draft_id = draft_id + 1
    service.preview_images.product_repository.get_task = lambda *_args, **_kwargs: {
        "items": [
            {
                "product_draft_id": draft_id,
                "status": "failed",
                "result": {"optimized_title": "Broken A"},
            },
            {
                "product_draft_id": other_draft_id,
                "status": "attention_required",
                "result": {"optimized_title": "Broken B"},
            },
        ]
    }

    with pytest.raises(PreviewExportInvalid) as excinfo:
        service.preview_images._export_rows(
            task["id"],
            [
                {"product_draft_id": draft_id, "manifest": {}},
                {"product_draft_id": other_draft_id, "manifest": {}},
            ],
            {},
            "workspace-a",
        )

    assert {error["product_draft_id"] for error in excinfo.value.errors} == {
        draft_id,
        other_draft_id,
    }
    assert all(error["code"] == "preview_export_invalid" for error in excinfo.value.errors)


def test_public_finalize_run_keeps_product_draft_id_on_failures(tmp_path: Path) -> None:
    """失败明细必须把 product_draft_id 透出给前端，否则「只看失败链接/一键剔除」全部失效。"""
    service, _task, _draft_id = _finished_service(tmp_path)

    run = service.preview_images._public_run(
        {
            "id": "run-1",
            "task_id": 1,
            "status": "publish_failed",
            "errors": [
                {"code": "preview_export_invalid", "message": "boom", "product_draft_id": 7},
                {
                    "code": "preview_publish_failed",
                    "message": "boom",
                    "asset_id": "asset-1",
                    "product_draft_id": 8,
                },
            ],
        }
    )

    assert [error["product_draft_id"] for error in run["errors"]] == [7, 8]
    assert run["errors"][1]["asset_id"] == "asset-1"


def _portrait_jpeg(color: str = "blue") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (400, 320), color).save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def test_sku_normalize_is_capped_per_draft_and_falls_back_to_main(tmp_path: Path) -> None:
    """规格图规范化有每链接上限：超出上限的变种不上传图床，直接用商品主图。"""
    service, _task, _draft_id = _finished_service(tmp_path)
    preview_images = service.preview_images
    published: list[bytes] = []

    def publisher(content: bytes, _content_type: str, _suffix: str, digest: str, _workspace: str) -> str:
        published.append(content)
        return f"https://bucket.cos.test/sku/{digest}.jpg"

    preview_images.publisher = publisher
    preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    # 每张内容不同，避免 sha256 去重把多次上传合并成一次（真实规格图也各不相同）。
    palette = ["red", "green", "blue", "black", "white", "gray", "orange"]
    preview_images.public_image_fetcher = lambda url: FetchedPublicImage(
        _portrait_jpeg(palette[int(str(url).rsplit("-", 1)[-1].split(".")[0])]),
        "image/jpeg",
        url,
    )

    records = [
        {"sku_id": f"SKU-{index}", "image_url": f"https://src.example.com/sku-{index}.jpg"}
        for index in range(7)
    ]
    overrides: dict = {}
    preview_images._normalize_sku_source_images(
        records=records,
        overrides=overrides,
        sku_state={
            "judged": True,
            "usable_source": True,
            "needs_normalize_variant_keys": [record["sku_id"] for record in records],
        },
        draft={},
        workspace_id="workspace-a",
        main_image="https://bucket.cos.test/preview/main.jpg",
    )

    resolved = overrides["variant_image_urls"]
    assert len(published) == 5
    assert [key for key, url in resolved.items() if "/sku/" in url] == [
        "SKU-0",
        "SKU-1",
        "SKU-2",
        "SKU-3",
        "SKU-4",
    ]
    assert resolved["SKU-5"] == "https://bucket.cos.test/preview/main.jpg"
    assert resolved["SKU-6"] == "https://bucket.cos.test/preview/main.jpg"


def test_sku_normalize_crops_every_variant_that_has_text_boxes(tmp_path: Path) -> None:
    """上限内的每个变种都要裁字，不能只裁其中一个。

    截图反馈「只裁剪了一个」的根因就在导出侧：``resolve_draft_usable`` 没把中文框
    带出来，``sku_state['sku_text_boxes']`` 为空，避让裁剪整段被跳过。这里直接喂
    中文框，断言 6 个变种里前 5 个都出了裁剪图，第 6 个按上限回退主图。
    """
    service, _task, _draft_id = _finished_service(tmp_path)
    preview_images = service.preview_images
    published: list[bytes] = []

    def publisher(content: bytes, _content_type: str, _suffix: str, digest: str, _workspace: str) -> str:
        published.append(content)
        return f"https://bucket.cos.test/sku/{digest}.jpg"

    preview_images.publisher = publisher
    preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    # 底色各不相同：内容相同的图会被 sha256 去重合并成一次上传，掩盖「每个变种都裁」。
    shades = ["white", "ivory", "lightyellow", "lightcyan", "lavender", "seashell"]
    preview_images.public_image_fetcher = lambda url: FetchedPublicImage(
        _image_with_bottom_band(shades[int(str(url).rsplit("-", 1)[-1].split(".")[0])]),
        "image/jpeg",
        url,
    )

    records = [
        {"sku_id": f"SKU-{index}", "image_url": f"https://src.example.com/sku-{index}.jpg"}
        for index in range(6)
    ]
    overrides: dict = {}
    preview_images._normalize_sku_source_images(
        records=records,
        overrides=overrides,
        sku_state={
            "judged": True,
            "usable_source": True,
            "needs_normalize_variant_keys": [],
            # 6 个变种都检出中文且文字位置已知。
            "sku_text_boxes": {record["sku_id"]: "0,560,600,700" for record in records},
        },
        draft={},
        workspace_id="workspace-a",
        main_image="https://bucket.cos.test/preview/main.jpg",
    )

    resolved = overrides["variant_image_urls"]
    assert len(published) == 5
    assert [key for key, url in resolved.items() if "/sku/" in url] == [
        "SKU-0", "SKU-1", "SKU-2", "SKU-3", "SKU-4",
    ]
    assert resolved["SKU-5"] == "https://bucket.cos.test/preview/main.jpg"
    # 每张裁剪图都是 800×800，且底部中文带被裁掉（画面下方只剩浅色底）。
    for content in published:
        with Image.open(BytesIO(content)) as image:
            assert image.size == (800, 800)
            bottom = image.convert("RGB").crop((0, 770, 800, 800))
            assert min(bottom.getextrema()[0]) > 200


def test_sku_normalize_falls_back_to_main_when_text_can_not_be_avoided(tmp_path: Path) -> None:
    """中文铺满、裁不出可用正方形时用商品主图，绝不把带中文的整图补方送去店小秘。"""
    service, _task, _draft_id = _finished_service(tmp_path)
    preview_images = service.preview_images
    published: list[bytes] = []

    def publisher(content: bytes, _content_type: str, _suffix: str, digest: str, _workspace: str) -> str:
        published.append(content)
        return f"https://bucket.cos.test/sku/{digest}.jpg"

    preview_images.publisher = publisher
    preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    preview_images.public_image_fetcher = lambda url: FetchedPublicImage(
        _image_with_bottom_band(), "image/jpeg", url,
    )

    overrides: dict = {}
    preview_images._normalize_sku_source_images(
        records=[{"sku_id": "SKU-0", "image_url": "https://src.example.com/sku-0.jpg"}],
        overrides=overrides,
        sku_state={
            "judged": True,
            "usable_source": True,
            "needs_normalize_variant_keys": [],
            # 文字框几乎覆盖整图：最大无文字正方形太小，裁剪会切掉主体。
            "sku_text_boxes": {"SKU-0": "0,0,600,690"},
        },
        draft={},
        workspace_id="workspace-a",
        main_image="https://bucket.cos.test/preview/main.jpg",
    )

    assert published == []
    assert overrides["variant_image_urls"]["SKU-0"] == "https://bucket.cos.test/preview/main.jpg"


def _image_with_bottom_band(background: str = "white") -> bytes:
    """600×700 浅色底图，底部 140px 放一条深色「文字带」，用于验证避让裁剪。"""
    image = Image.new("RGB", (600, 700), background)
    image.paste(Image.new("RGB", (600, 140), "black"), (0, 560))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def test_uncropable_variant_keys_flags_text_covered_images() -> None:
    """中文铺满、裁不出可用正方形时标记 uncropable，导出与预检据此改用商品主图。"""
    preview_images = PreviewImageService.__new__(PreviewImageService)
    stored = {
        "sku_text_boxes": {"SKU-0": "0,0,800,790", "SKU-1": "0,0,800,60"},
    }
    views = [
        {"sku_id": "SKU-0", "width": 800, "height": 800},
        {"sku_id": "SKU-1", "width": 800, "height": 800},
    ]
    raw = {"source_variant_records": [{"sku_id": "SKU-0"}, {"sku_id": "SKU-1"}]}

    assert preview_images._uncropable_variant_keys(stored, views, raw) == ["SKU-0"]


def test_infer_failed_draft_id_only_matches_snapshot(tmp_path: Path) -> None:
    """兜底异常的归属推断：能对上快照草稿才归因，否则保持整批失败。"""
    service, _task, draft_id = _finished_service(tmp_path)
    snapshot = [{"product_draft_id": draft_id}, {"product_draft_id": draft_id + 1}]

    assert service.preview_images._infer_failed_draft_id(KeyError(str(draft_id)), snapshot) == draft_id
    assert service.preview_images._infer_failed_draft_id(RuntimeError("boom"), snapshot) is None
    assert service.preview_images._infer_failed_draft_id(KeyError("999999"), snapshot) is None


def _pending_frozen_run(service, task, draft_id, export_format="dxm"):
    asset = service.register_preview_upload(
        task["id"], draft_id, _jpeg("purple"), "frozen.jpg", "image/jpeg", workspace_id="workspace-a"
    )
    service.preview_images.publisher = lambda _content, _kind, _suffix, digest, _ws: (
        f"https://bucket.cos.test/{digest}.jpg"
    )
    service.preview_images.trusted_public_url = lambda value: str(value).startswith("https://bucket.cos.test/")
    preview = service.task_preview(task["id"], workspace_id="workspace-a")["items"][0]
    items = [{
        "product_draft_id": draft_id,
        "expected_preview_revision": preview["preview_revision"],
        "expected_result_version": preview["result_version"],
        "overrides": {
            "title": preview["title"], "description": preview["description"],
            "core_fields": preview["core_fields"],
            "image_manifest_v2": {"main_asset_id": asset["id"], "carousel_asset_ids": [asset["id"]]},
        },
    }]
    started = service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="frozen-run",
        launch=False, export_format=export_format,
    )
    return started, items


def _workbook_values(path):
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        return {sheet.title: list(sheet.values) for sheet in workbook.worksheets}
    finally:
        workbook.close()


def _forbid_live_reads(monkeypatch, service):
    def forbidden(*_args, **_kwargs):
        pytest.fail("历史转换不得读取 live 商品、SKU 或图片，也不得发布")
    for target, names in (
        (service.repository, ("get_task", "get_draft", "get_drafts")),
        (service.preview_images.repository, ("get_assets", "get_asset", "get_publication")),
        (service.preview_images, ("_export_rows", "_row_sku_availability", "_source_main_fallback", "_materialize", "_publish_hash")),
        (service.preview_images.media_assets, ("list_draft_media",)),
    ):
        if target is not None:
            for name in names:
                monkeypatch.setattr(target, name, forbidden)


@pytest.mark.parametrize("export_format", ["dxm", "apparel", "general"])
def test_finalize_freezes_business_rows_and_history_never_reads_live(
    tmp_path, monkeypatch, export_format,
):
    service, task, draft_id = _finished_service(tmp_path)
    variants = [
        {"sku_id": "blue", "attributes": {"Color": "Blue"}, "image_url": "https://img.example.test/blue.jpg"},
        {"sku_id": "red", "attributes": {"Color": "Red"}, "image_url": "https://img.example.test/red.jpg"},
    ]
    with service.repository.database.sessions.begin() as session:
        draft = session.get(ProductDraftRow, draft_id)
        draft.raw_payload_json = json.dumps({"source_variant_records": variants})
    started, items = _pending_frozen_run(service, task, draft_id, export_format)
    repository = service.preview_images.repository
    before = repository.get_finalize_run(started["id"], "workspace-a")
    written = []
    name = "create_result_workbook" if export_format == "dxm" else "create_miaoshou_workbook"
    original_writer = getattr(preview_module, name)
    def capture(rows, *args, **kwargs):
        written.extend(deepcopy(rows))
        return original_writer(rows, *args, **kwargs)
    monkeypatch.setattr(preview_module, name, capture)
    completed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")
    assert completed["status"] == "completed", completed["errors"]
    stored = repository.get_finalize_run(started["id"], "workspace-a")
    frozen = [entry["export_row"] for entry in stored["snapshot"]]
    assert frozen == written
    assert frozen[0]["source_variant_records"] == variants
    assert stored["snapshot"][0]["_export_row_version"] == 1
    assert stored["snapshot_hash"] == before["snapshot_hash"]
    assert stored["request_hash"] == before["request_hash"]
    assert service.preview_images.begin_finalize(
        task["id"], items, workspace_id="workspace-a", idempotency_key="frozen-run",
        launch=False, export_format=export_format,
    )["id"] == started["id"]
    assert service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")["status"] == "completed"
    with service.repository.database.sessions.begin() as session:
        draft = session.get(ProductDraftRow, draft_id)
        draft.raw_payload_json = json.dumps({
            "source_variant_records": [], "source_variant_records_all": variants,
            "sku_name_deletes": ["Blue", "Red"], "source_image_urls": ["https://img.example.test/changed.jpg"],
        })
        draft.image_url = "https://img.example.test/new-main.jpg"
        draft.sku_availability_json = json.dumps({"status": "unavailable", "chinese_variant_keys": ["Blue"]})
        draft.preview_revision += 1
    item = task["items"][0]
    service.repository.update_item_progress(
        task["id"], item["id"], status="completed", workspace_id="workspace-a",
        result={**item["result"], "optimized_title": "Changed", "source_variant_records": []},
    )
    _forbid_live_reads(monkeypatch, service)
    for kind in ("apparel", "general"):
        expected = tmp_path / f"expected-{kind}.xlsx"
        preview_module.create_miaoshou_workbook(deepcopy(frozen), kind, expected)
        outcome = service.preview_images.export_miaoshou_workbook(
            task["id"], started["id"], kind, workspace_id="workspace-a",
        )
        actual = service.preview_images.miaoshou_download_path(
            task["id"], started["id"], kind, workspace_id="workspace-a",
        )
        assert outcome["product_count"] == 1
        assert _workbook_values(actual) == _workbook_values(expected)
    assert repository.get_finalize_run(started["id"], "workspace-a")["snapshot"] == stored["snapshot"]


@pytest.mark.parametrize("damage", ["legacy", "missing_row", "empty_row", "missing_fields", "version", "wrong_identity", "missing_entry"])
def test_history_rejects_incomplete_frozen_rows_without_live_fallback(tmp_path, monkeypatch, damage):
    service, task, draft_id = _finished_service(tmp_path)
    started, _ = _pending_frozen_run(service, task, draft_id)
    assert service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")["status"] == "completed"
    repository = service.preview_images.repository
    stored = repository.get_finalize_run(started["id"], "workspace-a")
    snapshot = deepcopy(stored["snapshot"])
    if damage == "legacy":
        snapshot[0].pop("_export_row_version")
        snapshot[0].pop("export_row")
    elif damage == "missing_row":
        snapshot[0].pop("export_row")
    elif damage == "empty_row":
        snapshot[0]["export_row"] = {}
    elif damage == "missing_fields":
        snapshot[0]["export_row"].pop("sku_source_usable")
    elif damage == "version":
        snapshot[0]["_export_row_version"] = 2
    elif damage == "wrong_identity":
        snapshot[0]["export_row"]["product_draft_id"] = draft_id + 1
    else:
        snapshot = []
    with repository.database.sessions.begin() as session:
        session.get(PreviewFinalizeRunRow, started["id"]).snapshot_json = json.dumps(snapshot)
    _forbid_live_reads(monkeypatch, service)
    assert service.preview_images.finalize_download_path(
        started["id"], task["id"], workspace_id="workspace-a",
    ).is_file()
    for kind in ("apparel", "general"):
        with pytest.raises(ValueError, match="该历史未保存完整业务快照.*请重新预检创建新导出"):
            service.preview_images.export_miaoshou_workbook(task["id"], started["id"], kind, workspace_id="workspace-a")
    assert repository.get_finalize_run(started["id"], "workspace-a")["snapshot"] == snapshot


@pytest.mark.parametrize("first_format", ["dxm", "apparel", "general"])
def test_legacy_keeps_existing_original_and_miaoshou_files(tmp_path, monkeypatch, first_format):
    service, task, draft_id = _finished_service(tmp_path)
    started, _ = _pending_frozen_run(service, task, draft_id, first_format)
    assert service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")["status"] == "completed"
    repository = service.preview_images.repository
    run = repository.get_finalize_run(started["id"], "workspace-a")
    original = Path(run["workbook_path"])
    existing = service.preview_images._miaoshou_destination(run, task["id"], "apparel")
    preview_module.create_miaoshou_workbook([run["snapshot"][0]["export_row"]], "apparel", existing)
    snapshot = [{key: value for key, value in entry.items() if key not in {"export_row", "_export_row_version"}}
                for entry in run["snapshot"]]
    with repository.database.sessions.begin() as session:
        session.get(PreviewFinalizeRunRow, started["id"]).snapshot_json = json.dumps(snapshot)
    expected_bytes = existing.read_bytes()
    _forbid_live_reads(monkeypatch, service)
    monkeypatch.setattr(preview_module, "create_miaoshou_workbook", lambda *_a, **_kw: pytest.fail("旧文件不应重建"))
    assert service.preview_images.finalize_download_path(started["id"], task["id"], workspace_id="workspace-a") == original
    service.preview_images.export_miaoshou_workbook(task["id"], started["id"], "apparel", workspace_id="workspace-a")
    assert service.preview_images.miaoshou_download_path(task["id"], started["id"], "apparel", workspace_id="workspace-a").read_bytes() == expected_bytes
    if first_format == "general":
        outcome = service.preview_images.export_miaoshou_workbook(task["id"], started["id"], "general", workspace_id="workspace-a")
        assert outcome["file"] == original.name
        assert service.preview_images.miaoshou_download_path(task["id"], started["id"], "general", workspace_id="workspace-a") == original
    else:
        with pytest.raises(ValueError, match="该历史未保存完整业务快照"):
            service.preview_images.export_miaoshou_workbook(task["id"], started["id"], "general", workspace_id="workspace-a")


@pytest.mark.parametrize("failure", ["publish", "writer", "stale_result", "stale_revision"])
def test_failed_or_stale_finalize_never_persists_frozen_rows(tmp_path, monkeypatch, failure):
    service, task, draft_id = _finished_service(tmp_path)
    started, _ = _pending_frozen_run(service, task, draft_id)
    repository = service.preview_images.repository
    before = repository.get_finalize_run(started["id"], "workspace-a")
    writer = preview_module.create_result_workbook
    if failure == "publish":
        def failed_publish(*_args):
            raise ValueError("test publication failure")
        monkeypatch.setattr(service.preview_images, "_publish_hash", failed_publish)
    def change_after_writing(rows, destination):
        writer(rows, destination)
        if failure == "writer":
            raise ValueError("test workbook failure")
        if failure == "stale_revision":
            with repository.database.sessions.begin() as session:
                session.get(ProductDraftRow, draft_id).preview_revision += 1
        else:
            item = task["items"][0]
            service.repository.update_item_progress(
                task["id"], item["id"], status="completed", workspace_id="workspace-a",
                result={**item["result"], "optimized_title": "late edit"},
            )
    monkeypatch.setattr(preview_module, "create_result_workbook", change_after_writing)
    # Force the final transactional checks to catch changes after staging.
    monkeypatch.setattr(service.preview_images, "_snapshot_current", lambda *_a: True)
    completed = service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")
    assert completed["status"] == ("publish_failed" if failure in {"publish", "writer"} else "stale")
    if failure == "writer":
        assert completed["errors"] == [{
            "content_hash": "",
            "product_draft_id": None,
            "code": "preview_finalize_failed",
            "message": "test workbook failure",
        }]
    after = repository.get_finalize_run(started["id"], "workspace-a")
    assert after["snapshot"] == before["snapshot"]
    assert after["snapshot_hash"] == before["snapshot_hash"]
    assert not after["workbook_path"]


@pytest.mark.parametrize("mutation", ["identity", "empty", "reorder", "late_token", "workspace", "incomplete"])
def test_completion_fences_identity_and_token_before_saving_rows(tmp_path, mutation):
    service, task, draft_id = _finished_service(tmp_path)
    started, _ = _pending_frozen_run(service, task, draft_id)
    repository = service.preview_images.repository
    claimed = repository.claim_finalize_run(started["id"], "workspace-a")
    original = deepcopy(claimed["snapshot"])
    if mutation == "reorder":
        with repository.database.sessions.begin() as session:
            row = session.get(PreviewFinalizeRunRow, started["id"])
            second = {**original[0], "product_draft_id": draft_id + 1}
            row.snapshot_json = json.dumps([*original, second])
        original.append(second)
    enhanced = [{**entry, "_export_row_version": 1, "export_row": {
        "product_draft_id": entry["product_draft_id"], "sku_source_usable": False,
        "preview_overrides": {"main_image": "https://img.example.test/main.jpg", "carousel_images": [], "detail_images": []},
    }} for entry in original]
    token = str(claimed["claim_token"])
    workspace = "workspace-a"
    expected = ValueError
    if mutation == "identity":
        enhanced[0]["overrides"] = {"title": "not the selected snapshot"}
    elif mutation == "empty":
        enhanced = []
    elif mutation == "reorder":
        enhanced.reverse()
    elif mutation == "late_token":
        with repository.database.sessions.begin() as session:
            session.get(PreviewFinalizeRunRow, started["id"]).claimed_at = "2000-01-01T00:00:00+00:00"
        repository.claim_finalize_run(started["id"], "workspace-a")
        expected = PreviewPublicationConflict
    elif mutation == "workspace":
        workspace = "workspace-b"
        expected = PreviewPublicationConflict
    else:
        enhanced[0]["export_row"].pop("sku_source_usable")
    with pytest.raises(expected):
        repository.mark_finalize_completed(
            started["id"], workspace, token, workbook_path=str(tmp_path / "invalid.xlsx"),
            row_count=1, product_count=len(enhanced), snapshot=enhanced,
        )
    after = repository.get_finalize_run(started["id"], "workspace-a")
    assert after["snapshot"] == original
    assert after["status"] == "publishing"


@pytest.mark.parametrize("has_result_variants", [False, True])
@pytest.mark.parametrize("deletion_evidence", ["source_variant_records_all", "sku_name_deletes"])
def test_legacy_deleted_all_skus_blocks_only_missing_result_variants(
    tmp_path, has_result_variants, deletion_evidence,
):
    service, task, draft_id = _finished_service(tmp_path)
    variants = [{"sku_id": "kept-old", "attributes": {"Color": "Blue"}}]
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft_id).raw_payload_json = json.dumps({
            "source_variant_records": [], deletion_evidence: variants,
        })
    if has_result_variants:
        item = task["items"][0]
        service.repository.update_item_progress(
            task["id"], item["id"], status="completed", workspace_id="workspace-a",
            result={**item["result"], "source_variant_records": variants},
        )
    entry = {"product_draft_id": draft_id, "manifest": {"main_asset_id": "a", "carousel_asset_ids": ["a"]}, "overrides": {}}
    if has_result_variants:
        rows = service.preview_images._export_rows(task["id"], [entry], {"a": "https://img.example.test/main.jpg"}, "workspace-a")
        assert rows[0]["source_variant_records"] == variants
    else:
        with pytest.raises(ValueError, match="没有保留的 SKU，请先恢复规格或重新采集"):
            service.preview_images._export_rows(task["id"], [entry], {"a": "https://img.example.test/main.jpg"}, "workspace-a")


def test_explicit_empty_sku_result_does_not_backfill_new_draft_variants(tmp_path):
    service, task, draft_id = _finished_service(tmp_path)
    item = task["items"][0]
    service.repository.update_item_progress(
        task["id"], item["id"], status="completed", workspace_id="workspace-a",
        result={**item["result"], "source_variant_records": []},
    )
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft_id).raw_payload_json = json.dumps({
            "source_variant_records": [{"sku_id": "new-sku", "attributes": {"Color": "Blue"}}],
        })
    rows = service.preview_images._export_rows(task["id"], [{"product_draft_id": draft_id,
        "manifest": {"main_asset_id": "a", "carousel_asset_ids": ["a"]}, "overrides": {}}],
        {"a": "https://img.example.test/main.jpg"}, "workspace-a")
    assert rows[0]["source_variant_records"] == []
    assert "new-sku" not in str(rows)
    service.repository.database.dispose()


def test_legacy_backfill_keeps_deleted_variant_records(tmp_path):
    service, task, draft_id = _finished_service(tmp_path)
    active = [{"sku_id": "blue", "attributes": {"Color": "Blue", "Size": "M"}}]
    deleted = [{"sku_id": "red", "attributes": {"Color": "Red", "Size": "M"}}]
    with service.repository.database.sessions.begin() as session:
        session.get(ProductDraftRow, draft_id).raw_payload_json = json.dumps({
            "source_variant_records": active, "source_variant_deleted_records": deleted,
        })
    rows = service.preview_images._export_rows(task["id"], [{"product_draft_id": draft_id,
        "manifest": {"main_asset_id": "a", "carousel_asset_ids": ["a"]}, "overrides": {}}],
        {"a": "https://img.example.test/main.jpg"}, "workspace-a")
    assert rows[0]["source_variant_records"] == active
    assert rows[0]["source_variant_deleted_records"] == deleted


def test_history_concurrent_writers_use_distinct_atomic_staging_files(tmp_path, monkeypatch):
    service, task, draft_id = _finished_service(tmp_path)
    started, _ = _pending_frozen_run(service, task, draft_id)
    assert service.preview_images.run_finalize(started["id"], workspace_id="workspace-a")["status"] == "completed"
    run = service.preview_images.repository.get_finalize_run(started["id"], "workspace-a")
    monkeypatch.setattr(service.preview_images.repository, "get_finalize_run", lambda *_a: deepcopy(run))
    writer = preview_module.create_miaoshou_workbook
    barrier = threading.Barrier(2)
    staged = []
    def concurrent_writer(rows, kind, destination):
        staged.append(destination)
        barrier.wait(timeout=10)
        return writer(rows, kind, destination)
    monkeypatch.setattr(preview_module, "create_miaoshou_workbook", concurrent_writer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(service.preview_images.export_miaoshou_workbook,
            task["id"], started["id"], "general", workspace_id="workspace-a") for _ in range(2)]
        assert all(future.result()["row_count"] > 0 for future in futures)
    destination = service.preview_images._miaoshou_destination(run, task["id"], "general")
    assert len(set(staged)) == 2
    assert all(path.parent == destination.parent and path != destination and not path.exists() for path in staged)
    assert _workbook_values(destination)
    original = destination.read_bytes()
    def failed_writer(_rows, _kind, temporary):
        temporary.write_bytes(b"partial xlsx")
        raise ValueError("test interrupted write")
    monkeypatch.setattr(preview_module, "create_miaoshou_workbook", failed_writer)
    with pytest.raises(ValueError, match="interrupted write"):
        service.preview_images.export_miaoshou_workbook(task["id"], started["id"], "general", workspace_id="workspace-a")
    assert destination.read_bytes() == original
    assert not list(destination.parent.glob(".*.xlsx"))
