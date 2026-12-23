from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..domain.preview_images import (
    MANIFEST_KEY,
    PreviewImageManifest,
    marketing_partial_exportable,
    snapshot_hash as calculate_snapshot_hash,
    task_item_result_version,
)
from .database import ProductProcessingDatabase
from .orm import (
    ProcessingTaskItemRow,
    ProcessingTaskRow,
    ProductDraftRow,
    utc_now,
)
from .preview_image_orm import (
    PreviewFinalizeRunRow,
    PreviewImageAssetRow,
    PreviewImagePublicationRow,
)


class PreviewPublicationConflict(RuntimeError):
    """Raised when a publication or finalization lease is not owned."""


class PreviewRevisionConflict(RuntimeError):
    """Raised when a revision-safe manifest mutation loses its compare-and-swap."""


class PreviewIdempotencyConflict(RuntimeError):
    """Raised when one finalization idempotency key is reused for another request."""


class PreviewSourceNotInLibrary(ValueError):
    """Raised when a source proxy is selected for export before joining the library."""


class PreviewSourceNotReady(ValueError):
    """Raised when a source proxy is used before its unified media is ready."""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loads(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def frozen_export_row_is_valid(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return False
    row = entry.get("export_row")
    if (
        type(entry.get("_export_row_version")) is not int
        or entry["_export_row_version"] != 1
        or not isinstance(row, Mapping)
        or row.get("product_draft_id") != entry.get("product_draft_id")
        or type(row.get("sku_source_usable")) is not bool
    ):
        return False
    overrides = row.get("preview_overrides")
    return (
        isinstance(overrides, Mapping)
        and isinstance(overrides.get("main_image"), str)
        and isinstance(overrides.get("carousel_images"), list)
        and isinstance(overrides.get("detail_images"), list)
    )


def _lease_times(lease_seconds: int) -> tuple[str, str]:
    if int(lease_seconds) <= 0:
        raise ValueError("preview lease must be positive")
    now = datetime.now(timezone.utc)
    return now.isoformat(), (now - timedelta(seconds=int(lease_seconds))).isoformat()


class PreviewImageRepository:
    """Workspace-scoped persistence for precheck image identity and leases."""

    def __init__(self, database: ProductProcessingDatabase):
        self.database = database

    def register_asset(
        self,
        *,
        workspace_id: str,
        task_id: int,
        product_draft_id: int,
        origin: str,
        identity_hash: str,
        managed_path: str,
        source_url: str,
        content_hash: str,
        content_type: str,
        byte_size: int,
        width: int,
        height: int,
        source_asset_id: str = "",
        media_asset_id: str = "",
        source_kind: str = "",
        sku_id: str = "",
    ) -> dict[str, Any]:
        workspace = str(workspace_id or "").strip()
        identity = str(identity_hash or "").strip().casefold()
        if not workspace or not identity:
            raise ValueError("preview asset workspace and identity are required")
        asset_id = str(
            uuid5(
                NAMESPACE_URL,
                f"preview-asset:{workspace}:{int(task_id)}:{int(product_draft_id)}:{identity}",
            )
        )
        values = {
            "id": asset_id,
            "workspace_id": workspace,
            "task_id": int(task_id),
            "product_draft_id": int(product_draft_id),
            "origin": str(origin or "source")[:32],
            "source_asset_id": str(source_asset_id or "")[:64],
            "media_asset_id": str(media_asset_id or "")[:36],
            "source_kind": str(source_kind or "")[:32],
            "sku_id": str(sku_id or "")[:64],
            "identity_hash": identity[:64],
            "access_token": uuid4().hex,
            "managed_path": str(managed_path or ""),
            "source_url": str(source_url or ""),
            "content_hash": str(content_hash or "").strip().casefold()[:64],
            "content_type": str(content_type or "")[:64],
            "byte_size": max(0, int(byte_size or 0)),
            "width": max(0, int(width or 0)),
            "height": max(0, int(height or 0)),
            "availability": "local" if managed_path else "materializing",
        }
        with self.database.sessions.begin() as session:
            session.execute(
                sqlite_insert(PreviewImageAssetRow)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=[
                        "workspace_id",
                        "task_id",
                        "product_draft_id",
                        "identity_hash",
                    ]
                )
            )
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.workspace_id == workspace,
                    PreviewImageAssetRow.task_id == int(task_id),
                    PreviewImageAssetRow.product_draft_id == int(product_draft_id),
                    PreviewImageAssetRow.identity_hash == identity[:64],
                )
            )
            if row is None:
                raise PreviewPublicationConflict(
                    "preview asset registration could not be loaded"
                )
            changed = False
            if not row.access_token:
                row.access_token = uuid4().hex
                changed = True
            # 代理资产按 identity 去重，重复注册不会更新已有行；这里对缺失的
            # sku_id 做一次回填，让改动前登记的任务也能拿到变种对应关系。
            target_sku_id = str(sku_id or "")[:64]
            if target_sku_id and not row.sku_id:
                row.sku_id = target_sku_id
                changed = True
            if changed:
                session.flush()
            return self._asset(row)

    def register_assets(
        self,
        entries: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Bulk register preview proxies in ONE write transaction.

        预检首屏每个素材都会注册 no-copy 代理；逐个 register_asset 会为每张图开一次
        写事务并抢同一个 SQLite 写锁，多 SKU 批次因此越开越慢。这里用单事务批量
        INSERT OR IGNORE，再一次性读回，语义与 register_asset 完全一致。
        """
        if not entries:
            return []
        normalized: list[dict[str, Any]] = []
        for entry in entries:
            workspace = str(entry.get("workspace_id") or "").strip()
            identity = str(entry.get("identity_hash") or "").strip().casefold()
            if not workspace or not identity:
                raise ValueError("preview asset workspace and identity are required")
            task_id = int(entry.get("task_id") or 0)
            draft_id = int(entry.get("product_draft_id") or 0)
            normalized.append(
                {
                    "id": str(
                        uuid5(
                            NAMESPACE_URL,
                            f"preview-asset:{workspace}:{task_id}:{draft_id}:{identity}",
                        )
                    ),
                    "workspace_id": workspace,
                    "task_id": task_id,
                    "product_draft_id": draft_id,
                    "origin": str(entry.get("origin") or "source")[:32],
                    "source_asset_id": str(entry.get("source_asset_id") or "")[:64],
                    "media_asset_id": str(entry.get("media_asset_id") or "")[:36],
                    "source_kind": str(entry.get("source_kind") or "")[:32],
                    "sku_id": str(entry.get("sku_id") or "")[:64],
                    "identity_hash": identity[:64],
                    "access_token": uuid4().hex,
                    "managed_path": str(entry.get("managed_path") or ""),
                    "source_url": str(entry.get("source_url") or ""),
                    "content_hash": str(entry.get("content_hash") or "").strip().casefold()[:64],
                    "content_type": str(entry.get("content_type") or "")[:64],
                    "byte_size": max(0, int(entry.get("byte_size") or 0)),
                    "width": max(0, int(entry.get("width") or 0)),
                    "height": max(0, int(entry.get("height") or 0)),
                    "availability": "local" if entry.get("managed_path") else "materializing",
                }
            )
        with self.database.sessions.begin() as session:
            asset_ids = [value["id"] for value in normalized]
            # 预检每次请求都会重放同一批代理（id 由 identity 确定性生成）。先按主键
            # 找出已存在的行，只插入新增的：否则每次都要为几百条已经存在的代理重新
            # 编译多值 INSERT，SQLAlchemy 编译开销比真正的写库还大。
            existing_ids: set[str] = set()
            for start in range(0, len(asset_ids), 500):
                existing_ids.update(
                    session.scalars(
                        select(PreviewImageAssetRow.id).where(
                            PreviewImageAssetRow.id.in_(asset_ids[start : start + 500])
                        )
                    ).all()
                )
            pending = [value for value in normalized if value["id"] not in existing_ids]
            # SQLite 老版本单语句变量上限 999；按 40 行/批插入，避免多 SKU 批次超限。
            for start in range(0, len(pending), 40):
                session.execute(
                    sqlite_insert(PreviewImageAssetRow)
                    .values(pending[start : start + 40])
                    .on_conflict_do_nothing(
                        index_elements=[
                            "workspace_id",
                            "task_id",
                            "product_draft_id",
                            "identity_hash",
                        ]
                    )
                )
            indexed: dict[str, PreviewImageAssetRow] = {}
            for start in range(0, len(asset_ids), 500):
                for row in session.scalars(
                    select(PreviewImageAssetRow).where(
                        PreviewImageAssetRow.id.in_(asset_ids[start : start + 500])
                    )
                ).all():
                    indexed[row.id] = row
            changed = False
            for value in normalized:
                row = indexed.get(value["id"])
                if row is None:
                    raise PreviewPublicationConflict(
                        "preview asset registration could not be loaded"
                    )
                if not row.access_token:
                    row.access_token = uuid4().hex
                    changed = True
                target_sku_id = str(value.get("sku_id") or "")[:64]
                if target_sku_id and not row.sku_id:
                    row.sku_id = target_sku_id
                    changed = True
            if changed:
                session.flush()
            return [self._asset(indexed[value["id"]]) for value in normalized]

    def get_asset(self, asset_id: str, workspace_id: str) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            return self._asset(row) if row else None

    def get_assets(
        self,
        asset_ids: Sequence[str],
        workspace_id: str,
        *,
        task_id: int | None = None,
        product_draft_id: int | None = None,
    ) -> list[dict[str, Any]]:
        ordered = list(dict.fromkeys(str(value or "").strip() for value in asset_ids))
        ordered = [value for value in ordered if value]
        if not ordered:
            return []
        with self.database.sessions() as session:
            statement = select(PreviewImageAssetRow).where(
                PreviewImageAssetRow.id.in_(ordered),
                PreviewImageAssetRow.workspace_id == str(workspace_id),
            )
            if task_id is not None:
                statement = statement.where(PreviewImageAssetRow.task_id == int(task_id))
            if product_draft_id is not None:
                statement = statement.where(
                    PreviewImageAssetRow.product_draft_id == int(product_draft_id)
                )
            rows = session.scalars(statement).all()
            indexed = {row.id: self._asset(row) for row in rows}
            return [indexed[value] for value in ordered if value in indexed]

    def list_assets(
        self,
        product_draft_id: int,
        workspace_id: str,
        *,
        task_id: int,
    ) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            statement = select(PreviewImageAssetRow).where(
                PreviewImageAssetRow.product_draft_id == int(product_draft_id),
                PreviewImageAssetRow.workspace_id == str(workspace_id),
                PreviewImageAssetRow.task_id == int(task_id),
            )
            rows = session.scalars(
                statement.order_by(PreviewImageAssetRow.created_at, PreviewImageAssetRow.id)
            ).all()
            return [self._asset(row) for row in rows]

    def list_assets_for_drafts(
        self,
        task_id: int,
        workspace_id: str,
        draft_ids: Sequence[int],
    ) -> dict[int, list[dict[str, Any]]]:
        """按草稿批量读取预览资产，供预检首屏一次取齐（避免 O(N) 次查询）。"""
        ids = list(dict.fromkeys(int(value) for value in draft_ids))
        if not ids:
            return {}
        with self.database.sessions() as session:
            rows = session.scalars(
                select(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.task_id == int(task_id),
                    PreviewImageAssetRow.product_draft_id.in_(ids),
                )
                .order_by(PreviewImageAssetRow.created_at, PreviewImageAssetRow.id)
            ).all()
            grouped: dict[int, list[dict[str, Any]]] = {value: [] for value in ids}
            for row in rows:
                grouped.setdefault(int(row.product_draft_id), []).append(self._asset(row))
            return grouped

    def list_media_proxies(
        self,
        product_draft_id: int,
        workspace_id: str,
        *,
        task_id: int,
    ) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            rows = session.scalars(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.product_draft_id == int(product_draft_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.task_id == int(task_id),
                    PreviewImageAssetRow.media_asset_id != "",
                ).order_by(PreviewImageAssetRow.created_at, PreviewImageAssetRow.id)
            ).all()
            return [self._asset(row) for row in rows]

    def list_assets_for_text_review(
        self,
        task_id: int,
        workspace_id: str,
        *,
        source_kind: str = "sku",
        draft_ids: Sequence[int] | None = None,
    ) -> list[dict[str, Any]]:
        """列出该任务下待复核文字的来源资产（按 source_kind，默认 SKU 规格图）。"""
        with self.database.sessions() as session:
            statement = select(PreviewImageAssetRow).where(
                PreviewImageAssetRow.task_id == int(task_id),
                PreviewImageAssetRow.workspace_id == str(workspace_id),
                PreviewImageAssetRow.source_kind == str(source_kind),
            )
            if draft_ids:
                statement = statement.where(
                    PreviewImageAssetRow.product_draft_id.in_(
                        [int(value) for value in draft_ids]
                    )
                )
            rows = session.scalars(
                statement.order_by(
                    PreviewImageAssetRow.product_draft_id, PreviewImageAssetRow.created_at
                )
            ).all()
            return [self._asset(row) for row in rows]

    def update_asset_text_review(
        self,
        asset_id: str,
        workspace_id: str,
        *,
        status: str,
        reason: str,
    ) -> dict[str, Any] | None:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            if row is None:
                return None
            row.text_review_status = str(status or "")[:32]
            row.text_review_reason = str(reason or "")[:240]
            row.updated_at = utc_now()
            session.flush()
            return self._asset(row)

    def claim_materialization(
        self,
        asset_id: str,
        workspace_id: str,
        lease_seconds: int = 180,
    ) -> dict[str, Any]:
        now, cutoff = _lease_times(lease_seconds)
        token = uuid4().hex
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            if row is None:
                raise LookupError("preview image asset not found")
            if row.managed_path and row.content_hash:
                return self._asset(row)
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    or_(
                        PreviewImageAssetRow.materialize_claim_token == "",
                        PreviewImageAssetRow.materialize_claimed_at < cutoff,
                    ),
                )
                .values(
                    availability="materializing",
                    materialize_claim_token=token,
                    materialize_claimed_at=now,
                    error_code="",
                    error_message="",
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image materialization is already active"
                )
            refreshed = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            value = self._asset(refreshed)
            value["materialize_claim_token"] = token
            return value

    def renew_materialization_claim(
        self,
        asset_id: str,
        workspace_id: str,
        claim_token: str,
    ) -> None:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.availability == "materializing",
                    PreviewImageAssetRow.materialize_claim_token == str(claim_token),
                )
                .values(materialize_claimed_at=utc_now(), updated_at=utc_now())
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image materialization claim changed"
                )

    def mark_materialization_succeeded(
        self,
        asset_id: str,
        workspace_id: str,
        claim_token: str,
        *,
        managed_path: str,
        content_hash: str,
        content_type: str,
        byte_size: int,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.availability == "materializing",
                    PreviewImageAssetRow.materialize_claim_token == str(claim_token),
                )
                .values(
                    managed_path=str(managed_path),
                    content_hash=str(content_hash).casefold(),
                    content_type=str(content_type),
                    byte_size=max(0, int(byte_size)),
                    width=max(0, int(width)),
                    height=max(0, int(height)),
                    availability="local",
                    materialize_claim_token="",
                    materialize_claimed_at="",
                    error_code="",
                    error_message="",
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image materialization claim changed"
                )
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            return self._asset(row)

    def mark_materialization_failed(
        self,
        asset_id: str,
        workspace_id: str,
        claim_token: str,
        code: str,
        message: str,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.availability == "materializing",
                    PreviewImageAssetRow.materialize_claim_token == str(claim_token),
                )
                .values(
                    availability="materialize_failed",
                    materialize_claim_token="",
                    materialize_claimed_at="",
                    error_code=str(code or "materialization_failed")[:64],
                    error_message=str(message or "")[:240],
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image materialization claim changed"
                )
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            return self._asset(row)

    def update_asset_materialized(
        self,
        asset_id: str,
        workspace_id: str,
        *,
        managed_path: str,
        content_hash: str,
        content_type: str,
        byte_size: int,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        """Persist already-owned local bytes (generated/upload/dimension paths)."""

        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                    PreviewImageAssetRow.materialize_claim_token == "",
                )
                .values(
                    managed_path=str(managed_path),
                    content_hash=str(content_hash).casefold(),
                    content_type=str(content_type),
                    byte_size=max(0, int(byte_size)),
                    width=max(0, int(width)),
                    height=max(0, int(height)),
                    availability="local",
                    error_code="",
                    error_message="",
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image asset is missing or materialization is active"
                )
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            return self._asset(row)

    def mark_asset_reused_public_url(
        self,
        asset_id: str,
        workspace_id: str,
        public_url: str,
        *,
        content_hash: str = "",
    ) -> dict[str, Any]:
        digest = str(content_hash or "").strip().casefold()
        with self.database.sessions.begin() as session:
            values: dict[str, Any] = {
                "availability": "published",
                "public_url": str(public_url),
                "error_code": "",
                "error_message": "",
                "updated_at": utc_now(),
            }
            if digest:
                values["content_hash"] = digest
            changed = session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                raise LookupError("preview image asset not found")
            if digest:
                session.execute(
                    sqlite_insert(PreviewImagePublicationRow)
                    .values(
                        workspace_id=str(workspace_id),
                        content_hash=digest,
                        status="published",
                        public_url=str(public_url),
                    )
                    .on_conflict_do_update(
                        index_elements=["workspace_id", "content_hash"],
                        set_={
                            "status": "published",
                            "public_url": str(public_url),
                            "claim_token": "",
                            "claimed_at": "",
                            "error_code": "",
                            "error_message": "",
                            "updated_at": utc_now(),
                        },
                    )
                )
                session.execute(
                    update(PreviewImageAssetRow)
                    .where(
                        PreviewImageAssetRow.workspace_id == str(workspace_id),
                        PreviewImageAssetRow.source_url == str(public_url),
                    )
                    .values(**values)
                )
            row = session.scalar(
                select(PreviewImageAssetRow).where(
                    PreviewImageAssetRow.id == str(asset_id),
                    PreviewImageAssetRow.workspace_id == str(workspace_id),
                )
            )
            return self._asset(row)

    def get_publication(
        self,
        workspace_id: str,
        content_hash: str,
    ) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.get(
                PreviewImagePublicationRow,
                (str(workspace_id), str(content_hash).casefold()),
            )
            return self._publication(row) if row else None

    def claim_publication(
        self,
        workspace_id: str,
        content_hash: str,
        lease_seconds: int = 180,
        *,
        content_type: str = "",
        byte_size: int = 0,
    ) -> dict[str, Any]:
        now, cutoff = _lease_times(lease_seconds)
        workspace = str(workspace_id)
        digest = str(content_hash).casefold()
        token = uuid4().hex
        with self.database.sessions.begin() as session:
            session.execute(
                sqlite_insert(PreviewImagePublicationRow)
                .values(
                    workspace_id=workspace,
                    content_hash=digest,
                    status="pending",
                    content_type=str(content_type or "")[:64],
                    byte_size=max(0, int(byte_size or 0)),
                )
                .on_conflict_do_nothing(
                    index_elements=["workspace_id", "content_hash"]
                )
            )
            existing = session.get(PreviewImagePublicationRow, (workspace, digest))
            if existing is None:
                raise PreviewPublicationConflict("publication row is missing")
            normalized_type = str(content_type or "")[:64]
            normalized_size = max(0, int(byte_size or 0))
            if (
                normalized_type
                and existing.content_type
                and existing.content_type != normalized_type
            ) or (
                normalized_size
                and int(existing.byte_size or 0)
                and int(existing.byte_size) != normalized_size
            ):
                raise PreviewPublicationConflict(
                    "preview publication metadata does not match its content hash"
                )
            claim_values: dict[str, Any] = {
                "status": "publishing",
                "claim_token": token,
                "claimed_at": now,
                "error_code": "",
                "error_message": "",
                "updated_at": utc_now(),
            }
            if normalized_type:
                claim_values["content_type"] = normalized_type
            if normalized_size:
                claim_values["byte_size"] = normalized_size
            claimed = session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.workspace_id == workspace,
                    PreviewImagePublicationRow.content_hash == digest,
                    PreviewImagePublicationRow.status != "published",
                    or_(
                        PreviewImagePublicationRow.status != "publishing",
                        PreviewImagePublicationRow.claimed_at < cutoff,
                    ),
                )
                .values(**claim_values)
            )
            row = session.get(PreviewImagePublicationRow, (workspace, digest))
            if row is None:
                raise PreviewPublicationConflict("publication row is missing")
            if row.status == "published":
                return self._publication(row)
            if claimed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview image publication is already active"
                )
            session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.workspace_id == workspace,
                    PreviewImageAssetRow.content_hash == digest,
                    PreviewImageAssetRow.availability != "published",
                )
                .values(availability="publishing", updated_at=utc_now())
            )
            value = self._publication(row)
            value["claim_token"] = token
            return value

    def invalidate_publication(
        self,
        workspace_id: str,
        content_hash: str,
        public_url: str,
    ) -> None:
        """Reopen a receipt only after the caller proved its exact URL invalid."""
        workspace = str(workspace_id)
        digest = str(content_hash).casefold()
        with self.database.sessions.begin() as session:
            session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.workspace_id == workspace,
                    PreviewImagePublicationRow.content_hash == digest,
                    PreviewImagePublicationRow.status == "published",
                    PreviewImagePublicationRow.public_url == str(public_url),
                )
                .values(
                    status="pending",
                    public_url="",
                    error_code="published_object_invalid",
                    error_message="configured COS object is no longer publicly readable",
                    updated_at=utc_now(),
                )
            )
            session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.workspace_id == workspace,
                    PreviewImageAssetRow.content_hash == digest,
                    PreviewImageAssetRow.public_url == str(public_url),
                )
                .values(
                    availability="local",
                    public_url="",
                    updated_at=utc_now(),
                )
            )

    def renew_publication_claim(
        self,
        workspace_id: str,
        content_hash: str,
        claim_token: str,
    ) -> None:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.workspace_id == str(workspace_id),
                    PreviewImagePublicationRow.content_hash
                    == str(content_hash).casefold(),
                    PreviewImagePublicationRow.status == "publishing",
                    PreviewImagePublicationRow.claim_token == str(claim_token),
                )
                .values(claimed_at=utc_now(), updated_at=utc_now())
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict("preview publication claim changed")

    def mark_publication_succeeded(
        self,
        workspace_id: str,
        content_hash: str,
        claim_token: str,
        public_url: str,
    ) -> dict[str, Any]:
        workspace = str(workspace_id)
        digest = str(content_hash).casefold()
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.workspace_id == workspace,
                    PreviewImagePublicationRow.content_hash == digest,
                    PreviewImagePublicationRow.status == "publishing",
                    PreviewImagePublicationRow.claim_token == str(claim_token),
                )
                .values(
                    status="published",
                    public_url=str(public_url),
                    claim_token="",
                    claimed_at="",
                    error_code="",
                    error_message="",
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict("preview publication claim changed")
            session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.workspace_id == workspace,
                    PreviewImageAssetRow.content_hash == digest,
                )
                .values(
                    availability="published",
                    public_url=str(public_url),
                    error_code="",
                    error_message="",
                    updated_at=utc_now(),
                )
            )
            row = session.get(PreviewImagePublicationRow, (workspace, digest))
            return self._publication(row)

    def mark_publication_failed(
        self,
        workspace_id: str,
        content_hash: str,
        claim_token: str,
        code: str,
        message: str,
    ) -> dict[str, Any]:
        workspace = str(workspace_id)
        digest = str(content_hash).casefold()
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.workspace_id == workspace,
                    PreviewImagePublicationRow.content_hash == digest,
                    PreviewImagePublicationRow.status == "publishing",
                    PreviewImagePublicationRow.claim_token == str(claim_token),
                )
                .values(
                    status="publish_failed",
                    claim_token="",
                    claimed_at="",
                    error_code=str(code or "publication_failed")[:64],
                    error_message=str(message or "")[:240],
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict("preview publication claim changed")
            session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.workspace_id == workspace,
                    PreviewImageAssetRow.content_hash == digest,
                    PreviewImageAssetRow.availability != "published",
                )
                .values(
                    availability="publish_failed",
                    error_code=str(code or "publication_failed")[:64],
                    error_message=str(message or "")[:240],
                    updated_at=utc_now(),
                )
            )
            row = session.get(PreviewImagePublicationRow, (workspace, digest))
            return self._publication(row)

    def save_preview_manifests(
        self,
        task_id: int,
        items: Sequence[Mapping[str, Any]],
        *,
        workspace_id: str,
    ) -> list[dict[str, Any]]:
        """Save a complete preview batch with one SQL transaction and CAS per draft."""

        with self.database.sessions.begin() as session:
            return self._save_preview_items(
                session,
                int(task_id),
                items,
                workspace_id=str(workspace_id),
                require_complete_finalize=False,
            )

    def create_finalize_run(
        self,
        *,
        workspace_id: str,
        task_id: int,
        snapshot: Sequence[Mapping[str, Any]] = (),
        items: Sequence[Mapping[str, Any]] | None = None,
        snapshot_hash: str = "",
        idempotency_key: str = "",
        request_hash: str = "",
        total_count: int | None = None,
        workbook_format: str = "dxm",
    ) -> dict[str, Any]:
        if str(workbook_format or "") not in {"dxm", "apparel", "general"}:
            raise ValueError("workbook format must be dxm, apparel or general")
        raw_request = [dict(entry) for entry in (items if items is not None else snapshot)]
        request_digest = str(
            request_hash or calculate_snapshot_hash(raw_request)
        ).casefold()
        if len(request_digest) != 64:
            raise ValueError("preview finalization request hash must be a SHA-256 value")
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("preview finalization workspace is required")
        supplied_key = str(idempotency_key or "").strip()
        # Request identity is available before any draft CAS. This lets a
        # repeated request return its persisted run even after revisions moved.
        stored_key = (supplied_key or f"request:{request_digest}")[:255]
        run_id = str(
            uuid5(
                NAMESPACE_URL,
                f"preview-finalize:{workspace}:{int(task_id)}:{stored_key}",
            )
        )
        with self.database.sessions.begin() as session:
            existing = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.workspace_id == workspace,
                    PreviewFinalizeRunRow.task_id == int(task_id),
                    PreviewFinalizeRunRow.idempotency_key == stored_key,
                )
            )
            if existing is not None:
                if existing.request_hash and existing.request_hash != request_digest:
                    raise PreviewIdempotencyConflict(
                        "preview finalization idempotency key was reused with another request"
                    )
                if not existing.request_hash:
                    existing.request_hash = request_digest
                return self._run(existing)

            if items is not None:
                entries = self._save_preview_items(
                    session,
                    int(task_id),
                    items,
                    workspace_id=workspace,
                    require_complete_finalize=True,
                )
            else:
                entries = [dict(entry) for entry in snapshot]
            calculated_digest = calculate_snapshot_hash(entries)
            supplied_digest = str(snapshot_hash or "").casefold()
            if supplied_digest and supplied_digest != calculated_digest:
                raise ValueError(
                    "preview finalization snapshot hash does not match its snapshot"
                )
            digest = supplied_digest or calculated_digest

            session.execute(
                sqlite_insert(PreviewFinalizeRunRow)
                .values(
                    id=run_id,
                    workspace_id=workspace,
                    task_id=int(task_id),
                    idempotency_key=stored_key,
                    request_hash=request_digest,
                    snapshot_hash=digest,
                    snapshot_json=_dumps(entries),
                    status="queued",
                    workbook_format=str(workbook_format or "dxm"),
                    total_count=(
                        max(0, int(total_count))
                        if total_count is not None
                        else len(
                            {
                                str(asset_id)
                                for entry in entries
                                for asset_id in entry.get("live_asset_ids", ())
                                if str(asset_id or "").strip()
                            }
                        )
                    ),
                )
                .on_conflict_do_nothing()
            )
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.workspace_id == workspace,
                    PreviewFinalizeRunRow.task_id == int(task_id),
                    PreviewFinalizeRunRow.idempotency_key == stored_key,
                )
            )
            matched_by_snapshot = False
            if row is None:
                # A semantically identical snapshot may have won through the
                # separate snapshot uniqueness boundary with another key.
                row = session.scalar(
                    select(PreviewFinalizeRunRow).where(
                        PreviewFinalizeRunRow.workspace_id == workspace,
                        PreviewFinalizeRunRow.task_id == int(task_id),
                        PreviewFinalizeRunRow.snapshot_hash == digest,
                    )
                )
                matched_by_snapshot = row is not None
            if row is None:
                raise PreviewPublicationConflict(
                    "preview finalization run could not be loaded"
                )
            # 快照哈希一致说明导出内容完全相同，属于幂等重放，直接返回已有 run。
            # request_hash 里含 expected_preview_revision 等 CAS 元数据，客户端或
            # 服务端字段升级后，同一份内容也会算出不同哈希；据此拒绝会让用户换键
            # 重试也永远卡在「重复提交」。
            if (
                not matched_by_snapshot
                and row.request_hash
                and row.request_hash != request_digest
            ):
                raise PreviewIdempotencyConflict(
                    "preview finalization request conflicts with the stored run"
                )
            return self._run(row)

    def _save_preview_items(
        self,
        session: Any,
        task_id: int,
        items: Sequence[Mapping[str, Any]],
        *,
        workspace_id: str,
        require_complete_finalize: bool,
    ) -> list[dict[str, Any]]:
        task = session.scalar(
            select(ProcessingTaskRow).where(
                ProcessingTaskRow.id == int(task_id),
                ProcessingTaskRow.workspace_id == workspace_id,
            )
        )
        if task is None:
            raise LookupError("preview image task not found")
        task_items = session.scalars(
            select(ProcessingTaskItemRow).where(
                ProcessingTaskItemRow.task_id == int(task_id)
            )
        ).all()
        task_items_by_draft = {
            int(row.product_draft_id): row
            for row in task_items
            if row.product_draft_id is not None
        }
        owned_draft_ids = {
            int(row.product_draft_id)
            for row in task_items
            if row.product_draft_id is not None
        }
        normalized_entries = [dict(entry) for entry in items]
        provided_ids = [
            int(entry.get("product_draft_id") or 0) for entry in normalized_entries
        ]
        if any(value <= 0 for value in provided_ids) or len(provided_ids) != len(
            set(provided_ids)
        ):
            raise ValueError("preview save must contain each positive draft id once")
        if not set(provided_ids).issubset(owned_draft_ids):
            raise LookupError("preview image target does not belong to this task")

        # 完整性校验（仅 finalize 执行，保存预览不校验）：允许提交任意「可导出项」
        # 的子集（如勾选「只看成功链接」只导出成功项），但拒绝超出可导出范围的草稿
        # （防止越界/重复/不可导出项混入）。只做子集判定（issubset），不再强求
        # 精确等于全部可导出项——子集导出本就是产品需求。
        if require_complete_finalize:
            excluded_ids = {
                int(value)
                for value in dict(_loads(task.settings_json, {}) or {}).get(
                    "excluded_preview_draft_ids", []
                )
                if str(value).isdigit()
            }

            def _item_exportable(row: Any) -> bool:
                # 失败/待确认、部分产出或媒体完整性未通过的链接一律不可 finalize，
                # 与预检页 exportable 判定和后端导出兜底保持同一口径。
                result = _loads(row.result_json, {}) or {}
                if marketing_partial_exportable(result):
                    return bool(str(result.get("optimized_title") or "").strip())
                if str(getattr(row, "status", "") or "") in {"failed", "attention_required"}:
                    return False
                if result.get("partial_result"):
                    return False
                media_integrity = result.get("media_integrity")
                if isinstance(media_integrity, Mapping) and media_integrity.get("ok") is False:
                    return False
                return bool(str(result.get("optimized_title") or "").strip())

            exportable_ids = {
                int(row.product_draft_id)
                for row in task_items
                if row.product_draft_id is not None
                and int(row.product_draft_id) not in excluded_ids
                and _item_exportable(row)
            }
            if not set(provided_ids).issubset(exportable_ids):
                raise ValueError(
                    "preview finalization contains drafts that are not exportable"
                )

        snapshots: list[dict[str, Any]] = []
        for entry, draft_id in sorted(
            zip(normalized_entries, provided_ids, strict=True),
            key=lambda pair: pair[1],
        ):
            if "expected_preview_revision" not in entry:
                raise PreviewRevisionConflict(
                    "expected preview revision is required"
                )
            expected_revision = int(entry["expected_preview_revision"])
            draft = session.scalar(
                select(ProductDraftRow).where(
                    ProductDraftRow.id == draft_id,
                    ProductDraftRow.workspace_id == workspace_id,
                )
            )
            if draft is None:
                raise LookupError("preview image draft not found")
            current_revision = int(draft.preview_revision or 0)
            if current_revision != expected_revision:
                raise PreviewRevisionConflict(
                    f"preview revision conflict: expected {expected_revision}, "
                    f"current {current_revision}"
                )
            item_row = task_items_by_draft.get(draft_id)
            current_result_version = task_item_result_version(
                _loads(item_row.result_json, {}) if item_row is not None else {}
            )
            if require_complete_finalize:
                expected_result_version = str(entry.get("expected_result_version") or "").casefold()
                if expected_result_version != current_result_version:
                    raise PreviewRevisionConflict(
                        "task item result version changed before finalization"
                    )
            raw_overrides = entry.get("overrides")
            overrides = dict(raw_overrides) if isinstance(raw_overrides, Mapping) else {}
            if MANIFEST_KEY in overrides:
                manifest = PreviewImageManifest.from_value(overrides.get(MANIFEST_KEY))
                manifest_value = manifest.as_dict()
                manifest_value["task_id"] = int(task_id)
                overrides[MANIFEST_KEY] = manifest_value
            else:
                manifest = PreviewImageManifest()

            live_ids = manifest.live_asset_ids()
            library_ids = tuple(manifest.library_asset_ids)
            referenced_ids = tuple(dict.fromkeys((*live_ids, *library_ids)))
            dropped_asset_ids: list[str] = []
            rows_by_id: dict[str, PreviewImageAssetRow] = {}
            if referenced_ids:
                rows = session.scalars(
                    select(PreviewImageAssetRow).where(
                        PreviewImageAssetRow.id.in_(referenced_ids),
                        PreviewImageAssetRow.workspace_id == workspace_id,
                        PreviewImageAssetRow.task_id == int(task_id),
                        PreviewImageAssetRow.product_draft_id == draft_id,
                    )
                ).all()
                rows_by_id = {row.id: row for row in rows}
                foreign_ids = tuple(
                    value for value in referenced_ids if value not in rows_by_id
                )
                if foreign_ids:
                    if require_complete_finalize:
                        # 导出：仍然严格拦截，但把草稿号与对不上的 asset id 带出来。
                        # 原来只有一句笼统英文，线上看不出是哪张图、属于谁。
                        raise LookupError(
                            "preview manifest references an asset outside its task or draft: "
                            f"draft={draft_id}, ids=[{', '.join(foreign_ids)}]"
                        )
                    # 保存（非导出）：自愈。引用串了（页面状态与库里的草稿/素材对不上）时
                    # 若直接报错，用户保存和导出都会被这一条脏引用整单卡死，界面上还看不出
                    # 是哪张图。这里把不属于本任务/草稿的引用剔除后落库，并把剔除的 id 回传
                    # 给前端提示用户重选；导出阶段依旧严格拦截。
                    allowed = set(rows_by_id)
                    manifest = PreviewImageManifest(
                        main_asset_id=(
                            manifest.main_asset_id
                            if manifest.main_asset_id in allowed
                            else ""
                        ),
                        carousel_asset_ids=tuple(
                            value
                            for value in manifest.carousel_asset_ids
                            if value in allowed
                        ),
                        detail_asset_ids=tuple(
                            value
                            for value in manifest.detail_asset_ids
                            if value in allowed
                        ),
                        library_asset_ids=tuple(
                            value
                            for value in manifest.library_asset_ids
                            if value in allowed
                        ),
                        semantic_asset_ids={
                            slot: value
                            for slot, value in manifest.semantic_asset_ids.items()
                            if value in allowed
                        },
                    )
                    manifest_value = manifest.as_dict()
                    manifest_value["task_id"] = int(task_id)
                    overrides[MANIFEST_KEY] = manifest_value
                    live_ids = manifest.live_asset_ids()
                    library_ids = tuple(manifest.library_asset_ids)
                    dropped_asset_ids = list(foreign_ids)
            # A source proxy must be added to the library before it may be
            # selected for export. Processed assets are always library-eligible.
            for asset_id in live_ids:
                row = rows_by_id.get(asset_id)
                if row is not None and row.source_kind and asset_id not in library_ids:
                    raise PreviewSourceNotInLibrary("请先将处理前图片加入素材库")
            if require_complete_finalize:
                # 主图允许为空：导出时 _export_rows 会回退来源主图，保证可一键导出。
                # 仅保留数据一致性校验：若已选主图，则必须保留在轮播中。
                if manifest.main_asset_id and manifest.main_asset_id not in manifest.carousel_asset_ids:
                    raise ValueError(
                        "preview finalization main image must be retained in carousel"
                    )

            # Accept only selected preview identities owned by this task/draft.
            # The no-copy proxy may have no QC status; the original generated
            # asset with the same media identity remains the QC authority.
            inherit_acceptances = "qc_user_accepted_asset_ids" not in overrides
            requested_acceptances = overrides.pop("qc_user_accepted_asset_ids", None)
            overrides.pop("qc_user_acceptances", None)
            live_media_ids = {
                str(rows_by_id[asset_id].media_asset_id or "")
                for asset_id in live_ids
                if asset_id in rows_by_id and rows_by_id[asset_id].media_asset_id
            }
            failed_media_ids = set()
            if live_media_ids:
                failed_media_ids = set(session.scalars(
                    select(PreviewImageAssetRow.media_asset_id).where(
                        PreviewImageAssetRow.workspace_id == workspace_id,
                        PreviewImageAssetRow.task_id == int(task_id),
                        PreviewImageAssetRow.product_draft_id == draft_id,
                        PreviewImageAssetRow.media_asset_id.in_(live_media_ids),
                        PreviewImageAssetRow.text_review_status == "qc_failed",
                    )
                ).all())
            previous_overrides = _loads(draft.preview_overrides_json, {}) or {}
            previous_manifest = previous_overrides.get(MANIFEST_KEY) or {}
            previous_task_id = previous_manifest.get("task_id")
            previous_acceptances = (
                previous_overrides.get("qc_user_acceptances") or []
                if previous_task_id == int(task_id)
                else []
            )
            previous_confirmed_by_media = {
                str(acceptance.get("media_asset_id") or ""): str(acceptance["confirmed_at"])
                for acceptance in previous_acceptances
                if isinstance(acceptance, Mapping)
                and acceptance.get("confirmed_at")
                and str(acceptance.get("media_asset_id") or "") in failed_media_ids
            }
            confirmed_by_media = (
                previous_confirmed_by_media.copy() if inherit_acceptances else {}
            )
            if isinstance(requested_acceptances, list):
                for asset_id in requested_acceptances:
                    if not isinstance(asset_id, str) or asset_id not in live_ids:
                        continue
                    row = rows_by_id.get(asset_id)
                    media_id = str(row.media_asset_id or "") if row is not None else ""
                    if media_id in failed_media_ids:
                        confirmed_by_media.setdefault(
                            media_id, previous_confirmed_by_media.get(media_id) or utc_now()
                        )
            overrides["qc_user_acceptances"] = [
                {"media_asset_id": media_id, "confirmed_at": confirmed_by_media[media_id]}
                for media_id in sorted(confirmed_by_media)
            ]

            serialized = _dumps(overrides)
            next_revision = current_revision
            if draft.preview_overrides_json != serialized:
                changed = session.execute(
                    update(ProductDraftRow)
                    .where(
                        ProductDraftRow.id == draft_id,
                        ProductDraftRow.workspace_id == workspace_id,
                        ProductDraftRow.preview_revision == expected_revision,
                    )
                    .values(
                        preview_overrides_json=serialized,
                        preview_revision=expected_revision + 1,
                        updated_at=utc_now(),
                    )
                )
                if changed.rowcount != 1:
                    raise PreviewRevisionConflict(
                        "preview revision changed during save"
                    )
                next_revision = expected_revision + 1
            snapshots.append(
                {
                    "product_draft_id": draft_id,
                    "preview_revision": next_revision,
                    "result_version": current_result_version,
                    "overrides": overrides,
                    "manifest": manifest.as_dict(),
                    "live_asset_ids": list(live_ids),
                    # 保存时被剔除的跨任务/草稿引用（正常为空），供前端提示用户重选这几张图。
                    "dropped_asset_ids": dropped_asset_ids,
                }
            )
        return snapshots

    def get_finalize_run(
        self,
        run_id: str,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            return self._run(row) if row else None

    def get_finalize(
        self,
        run_id: str,
        *,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        return self.get_finalize_run(run_id, workspace_id)

    def get_finalize_by_idempotency(
        self,
        task_id: int,
        idempotency_key: str,
        *,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        key = str(idempotency_key or "").strip()
        if not key:
            return None
        with self.database.sessions() as session:
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.task_id == int(task_id),
                    PreviewFinalizeRunRow.idempotency_key == key[:255],
                )
            )
            return self._run(row) if row else None

    def list_finalize_runs(
        self,
        task_id: int,
        *,
        workspace_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """按时间倒序列出该任务的最终导出记录。

        导出的表格由服务端落盘，run 记录也一直在库里；这个列表是「用户把下载下来的
        文件弄丢、又记不起是哪一次」时的找回入口。
        """
        with self.database.sessions() as session:
            rows = session.scalars(
                select(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.task_id == int(task_id),
                )
                .order_by(
                    PreviewFinalizeRunRow.created_at.desc(),
                    PreviewFinalizeRunRow.id.desc(),
                )
                .limit(max(1, int(limit)))
            ).all()
            return [self._run(row) for row in rows]

    def claim_finalize_run(
        self,
        run_id: str,
        workspace_id: str,
        # 租约默认对齐 finalize_deadline_seconds(1200s) 前的发布/收尾预算(900s)。
        # 此前 180s 过短：任务发布阶段在 ThreadPoolExecutor 并发发布图片时，
        # claimed_at 只在每次 future 完成后由 update_finalize_progress 刷新，
        # 一旦某张图发布卡住（DNS/网络/COS 抖动）长时间无进度，claimed_at 就
        # 无法刷新。此时若另一个共享同一 SQLite 的应用实例在 lifespan 里执行
        # recover_interrupted_finalize_runs，会把仍在真实运行的任务误判为
        # 「断线」而 reset→queued→重新 claim，旧 worker 心跳随即失败静默退出。
        # 延长租约可显著降低这种跨实例误判抢跑概率。
        lease_seconds: int = 900,
    ) -> dict[str, Any]:
        now, cutoff = _lease_times(lease_seconds)
        token = uuid4().hex
        with self.database.sessions.begin() as session:
            claimed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    or_(
                        PreviewFinalizeRunRow.status.in_(["queued", "publish_failed"]),
                        and_(
                            PreviewFinalizeRunRow.status == "publishing",
                            PreviewFinalizeRunRow.claimed_at < cutoff,
                        ),
                    ),
                )
                .values(
                    status="publishing",
                    claim_token=token,
                    claimed_at=now,
                    updated_at=utc_now(),
                )
            )
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            if row is None:
                raise LookupError("preview finalization run not found")
            if claimed.rowcount != 1:
                if row.status in {"completed", "stale"}:
                    return self._run(row)
                raise PreviewPublicationConflict(
                    "preview finalization is already active"
                )
            value = self._run(row)
            value["claim_token"] = token
            return value

    def recover_interrupted_finalize_runs(
        self, lease_seconds: int = 900
    ) -> list[dict[str, Any]]:
        """Requeue process-lost finalizations and release their local leases.

        Only rows whose claim lease has actually lapsed are reset. A run (or a
        publication / asset) still inside its lease is left untouched, so a
        freshly-started second application instance cannot steal an in-flight
        run from a live worker.

        The lease default mimics claim_finalize_run: it must be long enough to
        cover a slow publish phase where claimed_at cannot refresh while a
        hash blocks inside the worker pool, otherwise a second shared-DB
        instance would repeatedly steal a genuinely running finalization.
        """
        _, cutoff = _lease_times(lease_seconds)

        with self.database.sessions.begin() as session:
            now = utc_now()
            session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.status == "publishing",
                    or_(
                        PreviewFinalizeRunRow.claimed_at.is_(None),
                        PreviewFinalizeRunRow.claimed_at == "",
                        PreviewFinalizeRunRow.claimed_at < cutoff,
                    ),
                )
                .values(
                    status="queued",
                    claim_token="",
                    claimed_at="",
                    updated_at=now,
                )
            )
            session.execute(
                update(PreviewImagePublicationRow)
                .where(
                    PreviewImagePublicationRow.status == "publishing",
                    or_(
                        PreviewImagePublicationRow.claimed_at.is_(None),
                        PreviewImagePublicationRow.claimed_at == "",
                        PreviewImagePublicationRow.claimed_at < cutoff,
                    ),
                )
                .values(
                    status="publish_failed",
                    claim_token="",
                    claimed_at="",
                    error_code="worker_interrupted",
                    error_message="application restarted during preview publication",
                    updated_at=now,
                )
            )
            session.execute(
                update(PreviewImageAssetRow)
                .where(PreviewImageAssetRow.availability == "publishing")
                .values(availability="local", updated_at=now)
            )
            session.execute(
                update(PreviewImageAssetRow)
                .where(
                    PreviewImageAssetRow.availability == "materializing",
                    or_(
                        PreviewImageAssetRow.materialize_claimed_at.is_(None),
                        PreviewImageAssetRow.materialize_claimed_at == "",
                        PreviewImageAssetRow.materialize_claimed_at < cutoff,
                    ),
                )
                .values(
                    availability="materialize_failed",
                    materialize_claim_token="",
                    materialize_claimed_at="",
                    error_code="worker_interrupted",
                    error_message="application restarted during preview materialization",
                    updated_at=now,
                )
            )
            rows = session.scalars(
                select(PreviewFinalizeRunRow)
                .where(PreviewFinalizeRunRow.status == "queued")
                .order_by(PreviewFinalizeRunRow.created_at, PreviewFinalizeRunRow.id)
            ).all()
            return [self._run(row) for row in rows]

    def renew_finalize_claim(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
    ) -> None:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.status == "publishing",
                    PreviewFinalizeRunRow.claim_token == str(claim_token),
                )
                .values(claimed_at=utc_now(), updated_at=utc_now())
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview finalization claim changed"
                )

    def update_finalize_progress(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
        *,
        published_count: int,
        failed_count: int,
        errors: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {
            "published_count": max(0, int(published_count)),
            "failed_count": max(0, int(failed_count)),
            "claimed_at": utc_now(),
            "updated_at": utc_now(),
        }
        if errors is not None:
            values["errors_json"] = _dumps([dict(error) for error in errors])
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.status == "publishing",
                    PreviewFinalizeRunRow.claim_token == str(claim_token),
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview finalization claim changed"
                )
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            return self._run(row)

    def queue_finalize_retry(
        self,
        run_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            if row is None:
                raise LookupError("preview finalization run not found")
            # 重试前按当前任务设置剔除已被用户排除的草稿，避免旧快照继续
            # 被删除的链接阻挡（删除的链接不再参与预检导出）。
            if row.status == "publish_failed":
                task = session.scalar(
                    select(ProcessingTaskRow).where(
                        ProcessingTaskRow.id == int(row.task_id),
                        ProcessingTaskRow.workspace_id == str(workspace_id),
                    )
                )
                excluded_ids = {
                    int(value)
                    for value in dict(_loads(getattr(task, "settings_json", None), {}) or {}).get(
                        "excluded_preview_draft_ids", []
                    )
                    if str(value).isdigit()
                }
                if excluded_ids:
                    snapshot = list(_loads(row.snapshot_json, []) or [])
                    filtered = [
                        entry
                        for entry in snapshot
                        if int(entry.get("product_draft_id") or 0) not in excluded_ids
                    ]
                    if not filtered:
                        raise PreviewPublicationConflict(
                            "preview finalization retry has no exportable drafts (all excluded)"
                        )
                    if len(filtered) != len(snapshot):
                        row.snapshot_json = _dumps(filtered)
                        row.snapshot_hash = calculate_snapshot_hash(filtered)
            changed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.status == "publish_failed",
                    PreviewFinalizeRunRow.claim_token == "",
                )
                .values(status="queued", updated_at=utc_now())
            )
            if changed.rowcount != 1 and row.status not in {"queued", "completed", "stale"}:
                raise PreviewPublicationConflict(
                    "preview finalization cannot be retried in its current state"
                )
            return self._run(row)

    def mark_finalize_failed(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
        errors: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        serialized = [dict(error) for error in errors]
        return self._finish_finalize_run(
            run_id,
            workspace_id,
            claim_token,
            "publish_failed",
            {
                "failed_count": len(serialized),
                "errors_json": _dumps(serialized),
                "workbook_path": "",
                "row_count": 0,
                "product_count": 0,
            },
        )

    def mark_finalize_stale(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
    ) -> dict[str, Any]:
        return self._finish_finalize_run(
            run_id,
            workspace_id,
            claim_token,
            "stale",
            {"workbook_path": "", "row_count": 0, "product_count": 0},
        )

    def mark_finalize_completed(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
        *,
        workbook_path: str,
        row_count: int,
        product_count: int,
        snapshot: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.status == "publishing",
                    PreviewFinalizeRunRow.claim_token == str(claim_token),
                )
                .values(updated_at=utc_now())
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict("preview finalization claim changed")
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            original = _loads(row.snapshot_json, [])
            entries = [dict(entry) for entry in (original if snapshot is None else snapshot)]
            selection = [
                {key: value for key, value in entry.items()
                 if key not in {"_export_row_version", "export_row"}}
                for entry in entries
            ]
            original_selection = [
                {key: value for key, value in entry.items()
                 if key not in {"_export_row_version", "export_row"}}
                for entry in original
            ]
            if selection != original_selection:
                raise ValueError("preview finalization snapshot identity changed")
            for entry in entries:
                draft = session.scalar(
                    select(ProductDraftRow).where(
                        ProductDraftRow.id == int(entry.get("product_draft_id") or 0),
                        ProductDraftRow.workspace_id == str(workspace_id),
                    )
                )
                if draft is None or int(draft.preview_revision or 0) != int(
                    entry.get("preview_revision") or -1
                ):
                    row.status = "stale"
                    row.claim_token = ""
                    row.claimed_at = ""
                    row.workbook_path = ""
                    row.updated_at = utc_now()
                    session.flush()
                    return self._run(row)
                task_item = session.scalar(
                    select(ProcessingTaskItemRow).where(
                        ProcessingTaskItemRow.task_id == int(row.task_id),
                        ProcessingTaskItemRow.product_draft_id
                        == int(entry.get("product_draft_id") or 0),
                    )
                )
                if task_item is None or task_item_result_version(
                    _loads(task_item.result_json, {})
                ) != str(entry.get("result_version") or "").casefold():
                    row.status = "stale"
                    row.claim_token = ""
                    row.claimed_at = ""
                    row.workbook_path = ""
                    row.updated_at = utc_now()
                    session.flush()
                    return self._run(row)
            if not entries or len(entries) != int(product_count) or not all(
                frozen_export_row_is_valid(entry) for entry in entries
            ):
                raise ValueError("preview finalization requires complete frozen export rows")
            row.snapshot_json = _dumps(entries)
            row.status = "completed"
            row.published_count = int(row.total_count or 0)
            row.failed_count = 0
            row.errors_json = "[]"
            row.workbook_path = str(workbook_path)
            row.row_count = max(0, int(row_count))
            row.product_count = max(0, int(product_count))
            row.claim_token = ""
            row.claimed_at = ""
            row.updated_at = utc_now()
            session.flush()
            return self._run(row)

    def _finish_finalize_run(
        self,
        run_id: str,
        workspace_id: str,
        claim_token: str,
        status: str,
        values: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(PreviewFinalizeRunRow)
                .where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                    PreviewFinalizeRunRow.status == "publishing",
                    PreviewFinalizeRunRow.claim_token == str(claim_token),
                )
                .values(
                    **dict(values),
                    status=str(status),
                    claim_token="",
                    claimed_at="",
                    updated_at=utc_now(),
                )
            )
            if changed.rowcount != 1:
                raise PreviewPublicationConflict(
                    "preview finalization claim changed"
                )
            row = session.scalar(
                select(PreviewFinalizeRunRow).where(
                    PreviewFinalizeRunRow.id == str(run_id),
                    PreviewFinalizeRunRow.workspace_id == str(workspace_id),
                )
            )
            return self._run(row)

    @staticmethod
    def _asset(row: PreviewImageAssetRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "task_id": row.task_id,
            "product_draft_id": row.product_draft_id,
            "origin": row.origin,
            "source_asset_id": row.source_asset_id,
            "media_asset_id": row.media_asset_id,
            "source_kind": row.source_kind,
            "sku_id": row.sku_id,
            "identity_hash": row.identity_hash,
            "access_token": row.access_token,
            "managed_path": row.managed_path,
            "source_url": row.source_url,
            "content_hash": row.content_hash,
            "content_type": row.content_type,
            "byte_size": int(row.byte_size or 0),
            "width": int(row.width or 0),
            "height": int(row.height or 0),
            "availability": row.availability,
            "public_url": row.public_url,
            "error_code": row.error_code,
            "error_message": row.error_message,
            "text_review_status": row.text_review_status,
            "text_review_reason": row.text_review_reason,
            "materialize_claim_token": row.materialize_claim_token,
            "materialize_claimed_at": row.materialize_claimed_at,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _publication(row: PreviewImagePublicationRow) -> dict[str, Any]:
        return {
            "workspace_id": row.workspace_id,
            "content_hash": row.content_hash,
            "status": row.status,
            "public_url": row.public_url,
            "content_type": row.content_type,
            "byte_size": int(row.byte_size or 0),
            "claim_token": row.claim_token,
            "claimed_at": row.claimed_at,
            "error_code": row.error_code,
            "error_message": row.error_message,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _run(row: PreviewFinalizeRunRow) -> dict[str, Any]:
        errors = _loads(row.errors_json, [])
        snapshot = _loads(row.snapshot_json, [])
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "task_id": row.task_id,
            "idempotency_key": row.idempotency_key,
            "request_hash": row.request_hash,
            "snapshot_hash": row.snapshot_hash,
            "snapshot": snapshot if isinstance(snapshot, list) else [],
            "status": row.status,
            "workbook_format": str(row.workbook_format or "dxm"),
            "total_count": int(row.total_count or 0),
            "published_count": int(row.published_count or 0),
            "failed_count": int(row.failed_count or 0),
            "errors": errors if isinstance(errors, list) else [],
            "claim_token": row.claim_token,
            "claimed_at": row.claimed_at,
            "workbook_path": row.workbook_path,
            "workbook_ready": bool(row.status == "completed" and row.workbook_path),
            "row_count": int(row.row_count or 0),
            "product_count": int(row.product_count or 0),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
