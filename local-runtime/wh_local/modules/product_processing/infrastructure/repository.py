from __future__ import annotations

import json
import re
import time
import unicodedata
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, and_, delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from ..domain import sku_availability
from ..domain.preview_images import marketing_partial_exportable
from .database import ProductProcessingDatabase
from .orm import (
    AiStageCacheRow,
    ComboSourceRow,
    DailySelectionHandoffReceiptRow,
    DailySelectionIntakeRow,
    EnginePromptRow,
    EnginePromptTemplateRow,
    ProcessingStageReceiptRow,
    ProcessingTaskItemRow,
    ProcessingTaskRow,
    ProductProcessingBillingAttemptRow,
    ProductProcessingDiagnosticOutboxRow,
    ProductDraftRow,
    SourceImageAssetRow,
    utc_now,
)
from .media_asset_orm import MediaAssetRow, MediaBindingRow
from .media_asset_repository import media_binding_key


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def _json_scalar(column, path: str):
    """在库内取 JSON 标量；空字符串按空对象处理，避免历史脏数据让整个请求报错。"""
    return func.json_extract(func.coalesce(func.nullif(column, ""), "{}"), path)


def _iso_after(seconds: float) -> str:
    """Return an ISO-8601 UTC timestamp offset from now by ``seconds``.

    ``seconds`` may be negative (e.g. ``-300`` for a stale-claim cutoff five
    minutes in the past); do not clamp, otherwise stale reclaims trigger
    immediately instead of after the intended delay.
    """
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


# 采集批次展示名来源表：批次 ID 与列名一一对应（三张表分别属于三个采集渠道）。
_COLLECTION_BATCH_DISPLAY_NAME_SOURCES: tuple[tuple[str, str], ...] = (
    ("daily_selection_runs", "run_id"),
    ("shop_collection_batches", "batch_id"),
    ("plugin_onebound_capture_batches", "batch_id"),
)


def _collection_batch_display_name(table: str, row: Mapping[str, Any]) -> str:
    """已落库的展示名优先；为空（或含乱码替换符）时按来源渠道用源表字段现算。

    历史批次曾把 1688 搜索页 GBK 编码的 keywords 按 UTF-8 解码，落库的 display_name
    里全是 U+FFFD（界面上显示成「�����」）。这种情况一律忽略存储值，改由源字段现算，
    生成器修好后老批次也能自动恢复正确名称，不用改库。
    """
    stored = str(row.get("display_name") or "").strip()
    if stored and "\ufffd" not in stored:
        return stored
    # 懒加载：batch_naming 属 data_collection 包，避免模块级交叉导入。
    from wh_local.data_collection.batch_naming import (
        daily_selection_display_name,
        plugin_display_name,
        shop_display_name,
    )

    if table == "daily_selection_runs":
        return daily_selection_display_name(
            loads(row.get("criteria_json"), {}),
            loads(row.get("metadata_json"), {}),
            created_at=row.get("created_at"),
        )
    if table == "shop_collection_batches":
        return shop_display_name(
            shop_name=str(row.get("shop_name") or ""),
            platform=str(row.get("platform") or ""),
            created_at=row.get("created_at"),
        )
    return plugin_display_name(
        str(row.get("page_url") or ""), created_at=row.get("created_at")
    )


def _claimable_source_image_condition(lease_expires_at: str):
    """仍可领取的源图同步行：pending / failed，或租约已过期的 syncing。"""
    return or_(
        SourceImageAssetRow.sync_status.in_(["pending", "failed"]),
        and_(
            SourceImageAssetRow.sync_status == "syncing",
            or_(
                SourceImageAssetRow.sync_claimed_at == "",
                SourceImageAssetRow.sync_claimed_at <= lease_expires_at,
            ),
        ),
    )


def _normalized_history_title(value: object) -> str:
    text_value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"\s+", " ", text_value).strip()


def _complete_1688_source_url(value: object) -> bool:
    url = str(value or "").strip()
    return bool(
        re.match(r"^https?://(?:[^/]+\.)?1688\.com/", url, flags=re.IGNORECASE)
        and re.search(r"(?:offer/|offerId=|offer_id=)\d{3,}", url, flags=re.IGNORECASE)
    )


class StalePreviewRevision(RuntimeError):
    """Raised when a canvas result targets an older precheck revision."""


class PreviewSlotConflict(StalePreviewRevision):
    """Raised when the target image slot changed after canvas import."""


class StaleShopIntakeFence(RuntimeError):
    """Raised when a shop batch or item no longer owns its intake lease."""


class ProductProcessingRepository:
    SOURCE_IMAGE_SYNC_LEASE = timedelta(minutes=5)

    def __init__(self, database: ProductProcessingDatabase):
        self.database = database

    def create_draft(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = ProductDraftRow(**values)
            session.add(row)
            session.flush()
            return self._draft(row)

    # ---- 商品自定义组合：来源图暂存区（服务端持久化）----

    def list_combo_sources(self, workspace_id: str) -> list[dict[str, Any]]:
        with self.database.sessions.begin() as session:
            rows = session.scalars(
                select(ComboSourceRow)
                .where(ComboSourceRow.workspace_id == workspace_id)
                .order_by(ComboSourceRow.id.asc())
            ).all()
            return [self._combo_source(row) for row in rows]

    def add_combo_source(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = ComboSourceRow(**values)
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                # 幂等：同 workspace + source_key 已存在时，重读胜者记录返回。
                session.rollback()
                existing = session.scalar(
                    select(ComboSourceRow).where(
                        ComboSourceRow.workspace_id == values["workspace_id"],
                        ComboSourceRow.source_key == values["source_key"],
                    )
                )
                if existing is None:
                    raise
                return self._combo_source(existing)
            return self._combo_source(row)

    def remove_combo_source(self, source_id: int, workspace_id: str) -> bool:
        with self.database.sessions.begin() as session:
            result = session.execute(
                delete(ComboSourceRow).where(
                    ComboSourceRow.id == source_id,
                    ComboSourceRow.workspace_id == workspace_id,
                )
            )
            return bool(result.rowcount) if result.rowcount is not None else False

    def clear_combo_sources(self, workspace_id: str) -> int:
        with self.database.sessions.begin() as session:
            result = session.execute(
                delete(ComboSourceRow).where(ComboSourceRow.workspace_id == workspace_id)
            )
            return int(result.rowcount or 0)

    def begin_product_billing_attempt(
        self,
        *,
        task_id: int,
        item_id: int,
        workspace_id: str,
        kind: str,
        feature_key: str,
        account_id: str,
    ) -> dict[str, Any]:
        """Return the unfinished attempt or create the next durable ordinal.

        并发安全：同一 item/kind 的 ordinal 与 idempotency_key 唯一；若多个
        调用方在事务提交前同时看到同一 latest，后提交者会撞 UNIQUE 约束，
        这里捕获后重读胜者记录返回（幂等），而不是向上抛冲突。
        """
        try:
            with self.database.sessions.begin() as session:
                task = session.get(ProcessingTaskRow, task_id)
                item = session.get(ProcessingTaskItemRow, item_id)
                if (
                    task is None
                    or item is None
                    or task.workspace_id != workspace_id
                    or item.task_id != task_id
                ):
                    raise LookupError("product processing task item not found")
                latest = session.scalar(
                    select(ProductProcessingBillingAttemptRow)
                    .where(
                        ProductProcessingBillingAttemptRow.task_id == task_id,
                        ProductProcessingBillingAttemptRow.item_id == item_id,
                        ProductProcessingBillingAttemptRow.kind == kind,
                    )
                    .order_by(ProductProcessingBillingAttemptRow.attempt_ordinal.desc())
                    .limit(1)
                )
                if latest is not None and not latest.settlement_state.startswith("settled_"):
                    if latest.account_id != account_id or latest.feature_key != feature_key:
                        raise PermissionError("billing attempt ownership or feature mismatch")
                    # 早期幂等键只含 task/item 序号，重装或重置本地库后可能与远端历史键碰撞，
                    # 远端会回放旧的已结算 usage（status=succeeded）导致预留协议校验失败；
                    # 未拿到 usage_id 的旧格式失败尝试轮换为带随机后缀的新键后重试。
                    legacy_key = str(latest.idempotency_key or "")
                    if (
                        not latest.usage_id
                        and legacy_key
                        and not legacy_key.startswith("product_processing:v2:")
                        and latest.last_error
                        == "remote billing service returned an invalid response"
                    ):
                        latest.idempotency_key = (
                            f"product_processing:v2:{uuid4().hex}:"
                            f"{task_id}:{item_id}:{kind}:attempt:{latest.attempt_ordinal}"
                        )
                        latest.last_error = ""
                        session.flush()
                    return self._billing_attempt(latest)
                ordinal = int(latest.attempt_ordinal if latest is not None else 0) + 1
                row = ProductProcessingBillingAttemptRow(
                    workspace_id=workspace_id,
                    task_id=task_id,
                    item_id=item_id,
                    kind=kind,
                    feature_key=feature_key,
                    account_id=account_id,
                    attempt_ordinal=ordinal,
                    idempotency_key=(
                        f"product_processing:v2:{uuid4().hex}:"
                        f"{task_id}:{item_id}:{kind}:attempt:{ordinal}"
                    ),
                )
                session.add(row)
                session.flush()
                return self._billing_attempt(row)
        except IntegrityError:
            # 并发撞车：另一调用方已提交相同 ordinal，重读其最新记录并返回。
            with self.database.sessions.begin() as session:
                latest = session.scalar(
                    select(ProductProcessingBillingAttemptRow)
                    .where(
                        ProductProcessingBillingAttemptRow.task_id == task_id,
                        ProductProcessingBillingAttemptRow.item_id == item_id,
                        ProductProcessingBillingAttemptRow.kind == kind,
                    )
                    .order_by(ProductProcessingBillingAttemptRow.attempt_ordinal.desc())
                    .limit(1)
                )
                if latest is not None and not latest.settlement_state.startswith("settled_"):
                    return self._billing_attempt(latest)
                raise

    def record_product_billing_reservation(
        self,
        attempt_id: int,
        *,
        usage_id: str,
        remote_status: str,
    ) -> dict[str, Any]:
        if remote_status != "reserved" or not str(usage_id).strip():
            raise ValueError("remote billing did not return a reserved usage")
        with self.database.sessions.begin() as session:
            row = session.get(ProductProcessingBillingAttemptRow, attempt_id)
            if row is None:
                raise LookupError("product billing attempt not found")
            if row.settlement_state.startswith("settled_"):
                return self._billing_attempt(row)
            if row.usage_id and row.usage_id != usage_id:
                raise ValueError("remote billing usage changed for durable attempt")
            row.usage_id = str(usage_id)
            row.remote_status = "reserved"
            row.settlement_state = "settlement_pending" if row.desired_outcome else "reserved"
            row.last_error = ""
            row.updated_at = utc_now()
            session.flush()
            return self._billing_attempt(row)

    def mark_product_billing_desired_outcome(
        self,
        attempt_id: int,
        *,
        desired_outcome: str,
        error_message: str,
    ) -> dict[str, Any]:
        if desired_outcome not in {"succeeded", "failed"}:
            raise ValueError("unsupported billing desired outcome")
        with self.database.sessions.begin() as session:
            row = session.get(ProductProcessingBillingAttemptRow, attempt_id)
            if row is None:
                raise LookupError("product billing attempt not found")
            if not row.settlement_state.startswith("settled_"):
                row.desired_outcome = desired_outcome
                row.last_error = str(error_message)[:500]
                if row.usage_id:
                    row.settlement_state = "settlement_pending"
                row.updated_at = utc_now()
            session.flush()
            return self._billing_attempt(row)

    def mark_product_billing_settlement_pending(
        self, attempt_id: int, *, error_message: str
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = session.get(ProductProcessingBillingAttemptRow, attempt_id)
            if row is None:
                raise LookupError("product billing attempt not found")
            if not row.settlement_state.startswith("settled_"):
                row.settlement_state = "settlement_pending" if row.usage_id else "reserving"
                row.last_error = str(error_message)[:500]
                row.updated_at = utc_now()
            session.flush()
            return self._billing_attempt(row)

    def mark_product_billing_settled(
        self, attempt_id: int, *, remote_status: str
    ) -> dict[str, Any]:
        if remote_status not in {"succeeded", "failed"}:
            raise ValueError("remote billing returned a non-terminal settlement")
        with self.database.sessions.begin() as session:
            row = session.get(ProductProcessingBillingAttemptRow, attempt_id)
            if row is None:
                raise LookupError("product billing attempt not found")
            row.remote_status = remote_status
            row.settlement_state = f"settled_{remote_status}"
            row.last_error = ""
            row.updated_at = utc_now()
            session.flush()
            return self._billing_attempt(row)

    def product_billing_attempts(
        self,
        *,
        task_id: int | None = None,
        item_id: int | None = None,
        pending_only: bool = False,
    ) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            statement = select(ProductProcessingBillingAttemptRow)
            if task_id is not None:
                statement = statement.where(ProductProcessingBillingAttemptRow.task_id == task_id)
            if item_id is not None:
                statement = statement.where(ProductProcessingBillingAttemptRow.item_id == item_id)
            if pending_only:
                statement = statement.where(
                    ~ProductProcessingBillingAttemptRow.settlement_state.like("settled_%")
                )
            rows = session.scalars(
                statement.order_by(
                    ProductProcessingBillingAttemptRow.task_id,
                    ProductProcessingBillingAttemptRow.item_id,
                    ProductProcessingBillingAttemptRow.kind,
                    ProductProcessingBillingAttemptRow.attempt_ordinal,
                )
            ).all()
            return [self._billing_attempt(row) for row in rows]

    def create_draft_with_media(
        self,
        *,
        draft_values: dict[str, Any],
        media_entries: list[dict[str, Any]],
        handoff_id: str,
        idempotency_key: str,
        workspace_id: str,
        run_id: str,
        candidate_id: str,
        source_status: str,
        payload_sha256: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Create a V2 draft plus its media assets, bindings, and receipt atomically."""
        return self.create_drafts_with_media(
            [
                {
                    "draft_values": draft_values,
                    "media_entries": media_entries,
                    "handoff_id": handoff_id,
                    "idempotency_key": idempotency_key,
                    "workspace_id": workspace_id,
                    "run_id": run_id,
                    "candidate_id": candidate_id,
                    "source_status": source_status,
                    "payload_sha256": payload_sha256,
                }
            ]
        )[0]

    def create_drafts_with_media(
        self,
        requests: list[dict[str, Any]],
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """整批创建 V2 草稿 + 媒体资产/绑定 + 回执，全部收敛在同一个事务内。

        与逐个调用 :meth:`create_draft_with_media` 语义一致（回执唯一约束仍是
        重放边界），但把「一个商品一次事务」合并为「整批一次事务」：资产查询
        由「每个媒体项一次 SELECT」降为「整批一次 SELECT + 批内复用」，多 SKU
        入池时 SQL 条数不再随媒体项线性增长，也不再逐个 commit。
        """
        if not requests:
            return []
        workspace_ids = {str(item["workspace_id"]) for item in requests}
        identities: set[str] = set()
        for item in requests:
            for entry in item["media_entries"]:
                identities.add(str(entry.get("source_identity_hash") or ""))
        with self.database.sessions.begin() as session:
            draft_rows: list[ProductDraftRow] = []
            for item in requests:
                draft_row = ProductDraftRow(
                    media_contract_version=2, **dict(item["draft_values"])
                )
                session.add(draft_row)
                draft_rows.append(draft_row)
            # 一次 flush 分配全部草稿 id（绑定键依赖它）。
            session.flush()
            asset_cache: dict[tuple[str, str], MediaAssetRow] = {}
            if identities:
                for asset_row in session.scalars(
                    select(MediaAssetRow).where(
                        MediaAssetRow.workspace_id.in_(workspace_ids),
                        MediaAssetRow.source_identity_hash.in_(identities),
                    )
                ):
                    asset_cache[
                        (asset_row.workspace_id, asset_row.source_identity_hash)
                    ] = asset_row
            created_assets: list[MediaAssetRow] = []
            for item in requests:
                workspace_id = str(item["workspace_id"])
                for entry in item["media_entries"]:
                    source_identity_hash = str(entry.get("source_identity_hash") or "")
                    cache_key = (workspace_id, source_identity_hash)
                    if cache_key in asset_cache:
                        continue
                    asset_row = MediaAssetRow(
                        workspace_id=workspace_id,
                        origin="remote_source",
                        source_url=str(entry.get("source_url") or ""),
                        source_identity_hash=source_identity_hash,
                        status="pending",
                    )
                    session.add(asset_row)
                    asset_cache[cache_key] = asset_row
                    created_assets.append(asset_row)
            # 一次 flush 分配全部新资产 id（绑定 key 依赖它）。
            if created_assets:
                session.flush()
            for item, draft_row in zip(requests, draft_rows):
                workspace_id = str(item["workspace_id"])
                draft_id = int(draft_row.id)
                for entry in item["media_entries"]:
                    source_identity_hash = str(entry.get("source_identity_hash") or "")
                    asset_row = asset_cache[(workspace_id, source_identity_hash)]
                    role = str(entry.get("role") or "gallery")
                    slot_id = str(entry.get("slot_id") or "")
                    sku_id = str(entry.get("sku_id") or "")
                    variant_label = str(entry.get("variant_label") or "")
                    sort_order = int(entry.get("sort_order") or 0)
                    session.add(
                        MediaBindingRow(
                            workspace_id=workspace_id,
                            asset_id=asset_row.id,
                            product_draft_id=draft_id,
                            task_id=int(entry.get("task_id") or 0),
                            task_item_id=int(entry.get("task_item_id") or 0),
                            role=role,
                            slot_id=slot_id,
                            sku_id=sku_id,
                            variant_label=variant_label,
                            sort_order=sort_order,
                            binding_key=media_binding_key(
                                draft_id,
                                role,
                                slot_id,
                                sku_id,
                                variant_label,
                                source_identity_hash,
                                sort_order,
                            ),
                            active=1,
                        )
                    )
            # 回执整批一次查存量，只补缺失项。
            handoff_ids = [str(item["handoff_id"]) for item in requests]
            receipt_by_handoff: dict[str, DailySelectionHandoffReceiptRow] = {
                row.handoff_id: row
                for row in session.scalars(
                    select(DailySelectionHandoffReceiptRow).where(
                        DailySelectionHandoffReceiptRow.handoff_id.in_(handoff_ids)
                    )
                )
            }
            receipt_rows: list[DailySelectionHandoffReceiptRow] = []
            for item, draft_row in zip(requests, draft_rows):
                handoff_id = str(item["handoff_id"])
                receipt_row = receipt_by_handoff.get(handoff_id)
                if receipt_row is None:
                    receipt_row = DailySelectionHandoffReceiptRow(
                        handoff_id=handoff_id,
                        idempotency_key=str(item["idempotency_key"]),
                        workspace_id=str(item["workspace_id"]),
                        run_id=str(item["run_id"]),
                        candidate_id=str(item["candidate_id"]),
                        product_draft_id=int(draft_row.id),
                        source_status=str(item["source_status"]),
                        consumer_status="consumed",
                        payload_sha256=str(item["payload_sha256"]),
                    )
                    session.add(receipt_row)
                    receipt_by_handoff[handoff_id] = receipt_row
                receipt_rows.append(receipt_row)
            session.flush()
            return [
                (self._draft(draft_row), self._handoff_receipt(receipt_row))
                for draft_row, receipt_row in zip(draft_rows, receipt_rows)
            ]

    def intake_shop_candidate_with_media(
        self,
        *,
        draft_values: dict[str, Any],
        media_entries: list[dict[str, Any]],
        workspace_id: str,
        candidate_id: str,
        shop_fence: dict[str, Any] | None = None,
        allow_existing: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Create or refresh one shop draft and its source-media bindings atomically."""
        for attempt in range(3):
            try:
                return self._intake_shop_candidate_with_media_once(
                    draft_values=draft_values,
                    media_entries=media_entries,
                    workspace_id=workspace_id,
                    candidate_id=candidate_id,
                    shop_fence=shop_fence,
                    allow_existing=allow_existing,
                )
            except IntegrityError:
                if attempt == 2:
                    raise
            except OperationalError as error:
                if attempt == 2 or "locked" not in str(error).casefold():
                    raise
            time.sleep(0.01 * (attempt + 1))
        raise AssertionError("unreachable")

    def _intake_shop_candidate_with_media_once(
        self,
        *,
        draft_values: dict[str, Any],
        media_entries: list[dict[str, Any]],
        workspace_id: str,
        candidate_id: str,
        shop_fence: dict[str, Any] | None = None,
        allow_existing: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        with self._shop_intake_transaction() as session:
            if shop_fence is not None:
                self._assert_shop_intake_fence(
                    session, workspace_id=workspace_id, fence=shop_fence
                )
            draft_row = session.scalar(
                select(ProductDraftRow)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.candidate_id == candidate_id,
                    ProductDraftRow.source_type == "onebound_api",
                    ProductDraftRow.handoff_id.is_(None),
                )
                .order_by(ProductDraftRow.id.desc())
                .limit(1)
            )
            if draft_row is not None and draft_row.status in {"processing", "processed"}:
                # 默认去重：已处理/处理中草稿跳过。放行开关只复活 processed 草稿为草稿态刷新，
                # processing 仍跳过，避免与进行中的处理任务互相覆盖。
                if not (allow_existing and draft_row.status == "processed"):
                    return "skipped", self._draft(draft_row)

            if draft_row is None:
                draft_row = ProductDraftRow(media_contract_version=2, **draft_values)
                session.add(draft_row)
                action = "created"
            else:
                for key, value in draft_values.items():
                    setattr(draft_row, key, value)
                draft_row.status = "draft"
                draft_row.media_contract_version = 2
                draft_row.updated_at = utc_now()
                action = "refreshed"
            session.flush()

            draft_id = int(draft_row.id)
            session.execute(
                delete(MediaBindingRow).where(
                    MediaBindingRow.workspace_id == workspace_id,
                    MediaBindingRow.product_draft_id == draft_id,
                    MediaBindingRow.role.in_(("main", "gallery", "detail", "sku")),
                )
            )
            asset_by_identity: dict[str, MediaAssetRow] = {}
            for entry in media_entries:
                source_identity_hash = str(entry.get("source_identity_hash") or "")
                asset_row = asset_by_identity.get(source_identity_hash)
                if asset_row is None:
                    asset_row = session.scalar(
                        select(MediaAssetRow).where(
                            MediaAssetRow.workspace_id == workspace_id,
                            MediaAssetRow.source_identity_hash == source_identity_hash,
                        )
                    )
                    if asset_row is None:
                        asset_row = MediaAssetRow(
                            workspace_id=workspace_id,
                            origin="remote_source",
                            source_url=str(entry.get("source_url") or ""),
                            source_identity_hash=source_identity_hash,
                            status="pending",
                        )
                        session.add(asset_row)
                        session.flush()
                    asset_by_identity[source_identity_hash] = asset_row
                role = str(entry.get("role") or "gallery")
                slot_id = str(entry.get("slot_id") or "")
                sku_id = str(entry.get("sku_id") or "")
                variant_label = str(entry.get("variant_label") or "")
                sort_order = int(entry.get("sort_order") or 0)
                session.add(
                    MediaBindingRow(
                        workspace_id=workspace_id,
                        asset_id=asset_row.id,
                        product_draft_id=draft_id,
                        task_id=int(entry.get("task_id") or 0),
                        task_item_id=int(entry.get("task_item_id") or 0),
                        role=role,
                        slot_id=slot_id,
                        sku_id=sku_id,
                        variant_label=variant_label,
                        sort_order=sort_order,
                        binding_key=media_binding_key(
                            draft_id,
                            role,
                            slot_id,
                            sku_id,
                            variant_label,
                            source_identity_hash,
                            sort_order,
                        ),
                        active=1,
                    )
                )
            session.flush()
            return action, self._draft(draft_row)

    @staticmethod
    def _assert_shop_intake_fence(session: Any, *, workspace_id: str, fence: dict[str, Any]) -> None:
        """Validate both leases while holding the same SQLite writer transaction."""
        required = (
            "batch_id", "batch_lease_owner", "batch_lease_token",
            "item_id", "item_lease_owner", "item_lease_token", "offer_id",
        )
        if any(not str(fence.get(key) or "") for key in required):
            raise StaleShopIntakeFence("shop intake fence is incomplete")
        row = session.execute(
            text(
                """SELECT 1
                FROM shop_collection_batches AS batch
                JOIN shop_collection_items AS item ON item.batch_id = batch.batch_id
                WHERE batch.batch_id = :batch_id
                  AND batch.workspace_id = :workspace_id
                  AND batch.status = 'enriching'
                  AND batch.lease_owner = :batch_lease_owner
                  AND batch.lease_token = :batch_lease_token
                  AND batch.lease_expires_at > datetime('now')
                  AND item.item_id = :item_id
                  AND item.workspace_id = :workspace_id
                  AND item.offer_id = :offer_id
                  AND item.detail_status = 'running'
                  AND item.lease_owner = :item_lease_owner
                  AND item.lease_token = :item_lease_token
                  AND item.lease_expires_at > datetime('now')"""
            ),
            {key: str(fence[key]) for key in required} | {"workspace_id": workspace_id},
        ).first()
        if row is None:
            raise StaleShopIntakeFence("shop intake lease is stale or batch was cancelled")

    @contextmanager
    def _shop_intake_transaction(self):
        """Acquire SQLite's writer lease before reading a replayable candidate."""
        if isinstance(self.database.engine.pool, StaticPool):
            with self.database.shop_intake_lock:
                with self.database.sessions.begin() as session:
                    yield session
            return
        with self.database.sessions() as session:
            if session.get_bind().dialect.name != "sqlite":
                with session.begin():
                    yield session
                return
            session.execute(text("BEGIN IMMEDIATE"))
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    def draft_by_candidate(
        self,
        candidate_id: str,
        workspace_id: str = "local",
        *,
        source_type: str | None = None,
    ) -> dict[str, Any] | None:
        if not candidate_id:
            return None
        with self.database.sessions() as session:
            statement = select(ProductDraftRow).where(
                ProductDraftRow.workspace_id == workspace_id,
                ProductDraftRow.candidate_id == candidate_id,
            )
            if source_type is not None:
                statement = statement.where(ProductDraftRow.source_type == source_type)
            row = session.scalar(statement.order_by(ProductDraftRow.id.desc()).limit(1))
            return self._draft(row) if row else None

    def draft_by_source_ref(
        self,
        source_ref: str,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        """按规范化来源 URL（source_ref）找同款草稿，用于跨采集路径去重。

        插件的 candidate_id 是 ``plugin:<platform>:<id|url>``，选品入池的是
        ``1688:<offer_id>``，两者永远对不上；只有同一个商品页的规范化 URL 可以
        跨路径识别。空 source_ref 一律视为不可比（直接返回 None），否则所有
        手工草稿（source_ref 为空串）会互相误命中。
        """
        text = (source_ref or "").strip()
        if not text:
            return None
        with self.database.sessions() as session:
            row = session.scalar(
                select(ProductDraftRow)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.source_ref == text,
                    ProductDraftRow.status != "deleted",
                )
                .order_by(ProductDraftRow.id.desc())
                .limit(1)
            )
            return self._draft(row) if row else None

    def get_draft(
        self, draft_id: int, *, include_deleted: bool = False, workspace_id: str = "local"
    ) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            statement = select(ProductDraftRow).where(
                ProductDraftRow.id == draft_id,
                ProductDraftRow.workspace_id == workspace_id,
            )
            if not include_deleted:
                statement = statement.where(ProductDraftRow.status != "deleted")
            row = session.scalar(statement)
            return self._draft(row) if row else None

    def get_drafts(
        self,
        draft_ids: Iterable[int],
        *,
        include_deleted: bool = False,
        workspace_id: str = "local",
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(int(item) for item in draft_ids))
        if not ids:
            return []
        with self.database.sessions() as session:
            statement: Select[tuple[ProductDraftRow]] = select(ProductDraftRow).where(
                ProductDraftRow.id.in_(ids),
                ProductDraftRow.workspace_id == workspace_id,
            )
            if not include_deleted:
                statement = statement.where(ProductDraftRow.status != "deleted")
            rows = session.scalars(statement).all()
            indexed = {row.id: self._draft(row) for row in rows}
            return [indexed[item] for item in ids if item in indexed]

    def drafts_preview_meta(
        self,
        draft_ids: Iterable[int],
        *,
        workspace_id: str = "local",
    ) -> dict[int, dict[str, Any]]:
        """轻量读取预检所需草稿字段，不解析 raw_payload（大字段）。

        预检首屏/分页只需要 preview_overrides、revision 和 media contract 版本；
        原先 ``get_drafts`` 会为每条草稿解析完整 raw_payload，500 条时是主要 CPU/内存开销。
        """
        ids = list(dict.fromkeys(int(item) for item in draft_ids))
        if not ids:
            return {}
        with self.database.sessions() as session:
            rows = session.execute(
                select(
                    ProductDraftRow.id,
                    ProductDraftRow.preview_overrides_json,
                    ProductDraftRow.preview_revision,
                    ProductDraftRow.media_contract_version,
                ).where(
                    ProductDraftRow.id.in_(ids),
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status != "deleted",
                )
            ).all()
        meta: dict[int, dict[str, Any]] = {}
        for row in rows:
            overrides = loads(row.preview_overrides_json, {})
            if not isinstance(overrides, dict):
                overrides = {}
            meta[int(row.id)] = {
                "preview_overrides": overrides,
                "preview_revision": int(row.preview_revision or 0),
                "media_contract_version": int(row.media_contract_version or 1),
            }
        return meta

    def list_drafts(
        self,
        status: str | None,
        limit: int,
        offset: int,
        *,
        selection_run_id: str | None = None,
        source_type: str | None = None,
        workspace_id: str = "local",
    ) -> tuple[list[dict[str, Any]], bool]:
        with self.database.sessions() as session:
            statement = select(ProductDraftRow).where(ProductDraftRow.workspace_id == workspace_id)
            if status == "all":
                # 货源成本等资产总览要跨状态看成本：all = 除已删除外的全部草稿。
                # 「处理完成」只是 status=processed，数据仍在，不能从总览里消失。
                statement = statement.where(ProductDraftRow.status != "deleted")
            elif status:
                statement = statement.where(ProductDraftRow.status == status)
            else:
                statement = statement.where(ProductDraftRow.status == "draft")
            if selection_run_id is not None:
                if selection_run_id == "__unassigned__":
                    statement = statement.where(ProductDraftRow.selection_run_id.is_(None))
                else:
                    statement = statement.where(ProductDraftRow.selection_run_id == selection_run_id)
            if source_type is not None:
                statement = statement.where(ProductDraftRow.source_type == source_type)
            statement = statement.order_by(ProductDraftRow.created_at.desc(), ProductDraftRow.id.desc()).offset(offset).limit(limit + 1)
            rows = session.scalars(statement).all()
            return [self._draft(row) for row in rows[:limit]], len(rows) > limit

    def collection_batch_display_names(self, batch_ids: Iterable[str]) -> dict[str, str]:
        """批量解析采集批次展示名，供草稿列表直接带出。

        草稿列表本身不按批次过滤，而 ``list_draft_batches`` 只统计草稿池内的
        待处理批次，因此「已完成」等视图在前端拿不到批次名、只能回落显示 UUID。
        这里对三张采集源表各做一次 IN 查询补上；未命中（手工录入 / 未分组）不进结果。
        """
        ids = [str(item).strip() for item in batch_ids]
        ids = [item for item in dict.fromkeys(ids) if item and item != "__unassigned__"]
        if not ids:
            return {}
        resolved: dict[str, str] = {}
        with self.database.sessions() as session:
            for table, key in _COLLECTION_BATCH_DISPLAY_NAME_SOURCES:
                pending = [item for item in ids if item not in resolved]
                if not pending:
                    break
                params = {f"batch_id_{index}": item for index, item in enumerate(pending)}
                placeholders = ", ".join(f":{name}" for name in params)
                try:
                    rows = (
                        session.execute(
                            text(f"SELECT * FROM {table} WHERE {key} IN ({placeholders})"),
                            params,
                        )
                        .mappings()
                        .all()
                    )
                except Exception:
                    continue
                for row in rows:
                    batch_id = str(row.get(key) or "")
                    if batch_id and batch_id not in resolved:
                        display_name = _collection_batch_display_name(table, row)
                        if display_name:
                            resolved[batch_id] = display_name
        return resolved

    def task_batch_names(self, task_ids: Iterable[int]) -> dict[int, list[str]]:
        """统计每个处理任务的子项来自哪些采集批次，返回 task_id → 批次展示名。

        历史列表的标题统一是「产品处理任务」，看不出这批处理的是哪个采集批次；
        这里按子项草稿的 ``selection_run_id`` 反查采集批次名（与采集批次下拉同一套命名），
        商品数多的批次排在前面。手工采集的草稿没有批次，不会出现在结果里。
        """
        ids = [int(item) for item in task_ids]
        if not ids:
            return {}
        params = {f"task_id_{index}": item for index, item in enumerate(ids)}
        placeholders = ", ".join(f":{name}" for name in params)
        with self.database.sessions() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT i.task_id AS task_id, d.selection_run_id AS batch_id, "
                        "COUNT(*) AS item_count "
                        "FROM product_processing_task_items i "
                        "JOIN product_processing_drafts d ON d.id = i.product_draft_id "
                        f"WHERE i.task_id IN ({placeholders}) "
                        "AND d.selection_run_id IS NOT NULL AND d.selection_run_id != '' "
                        "GROUP BY i.task_id, d.selection_run_id"
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        grouped: dict[int, list[tuple[int, str]]] = {}
        for row in rows:
            grouped.setdefault(int(row["task_id"]), []).append(
                (int(row["item_count"]), str(row["batch_id"]))
            )
        resolved = self.collection_batch_display_names(
            batch_id for entries in grouped.values() for _, batch_id in entries
        )
        result: dict[int, list[str]] = {}
        for task_id, entries in grouped.items():
            entries.sort(key=lambda entry: (-entry[0], entry[1]))
            names = [resolved[batch_id] for _, batch_id in entries if batch_id in resolved]
            result[task_id] = list(dict.fromkeys(names))
        return result

    def list_draft_batches(
        self,
        limit: int,
        offset: int,
        *,
        workspace_id: str = "local",
    ) -> tuple[list[dict[str, Any]], bool]:
        """聚合草稿池批次（按 selection_run_id 分组），最新批次在前。

        只统计仍留在草稿池的待处理草稿（``status='draft'``），与
        :meth:`list_drafts` 的默认口径一致：批次条数 = 点进去能看到的草稿数，
        某批次的草稿全部提交处理后该批次自动从面板消失。

        返回每个批次的标识、条数、首末时间，并为每个批次抽取一条最新草稿的
        raw_payload 以解析采集入口（collection_channel）与平台（source_platform）。
        """
        with self.database.sessions() as session:
            statement = (
                select(
                    ProductDraftRow.selection_run_id,
                    func.count().label("draft_count"),
                    func.min(ProductDraftRow.created_at).label("first_created_at"),
                    func.max(ProductDraftRow.updated_at).label("latest_updated_at"),
                )
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "draft",
                )
                .group_by(ProductDraftRow.selection_run_id)
                .order_by(func.max(ProductDraftRow.created_at).desc())
                .offset(offset)
                .limit(limit + 1)
            )
            rows = session.execute(statement).all()
            # 一次取回每个批次的样本草稿（窗口函数取每个 selection_run_id 最新一条），
            # 避免 200 个批次逐个查样本造成的 N+1。
            ranked = (
                select(
                    ProductDraftRow.selection_run_id.label("rid"),
                    ProductDraftRow.raw_payload_json.label("raw_payload_json"),
                    ProductDraftRow.source_type.label("source_type"),
                    func.row_number()
                    .over(
                        partition_by=ProductDraftRow.selection_run_id,
                        order_by=(
                            ProductDraftRow.created_at.desc(),
                            ProductDraftRow.id.desc(),
                        ),
                    )
                    .label("rn"),
                )
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "draft",
                )
                .subquery()
            )
            samples = {
                (str(row.rid) if row.rid is not None else ""): row
                for row in session.execute(select(ranked).where(ranked.c.rn == 1))
            }
            batch_ids = [
                str(row.selection_run_id) if row.selection_run_id is not None else ""
                for row in rows[:limit]
            ]
            # 批次展示名改为一次批量解析（三张源表各一条 IN 查询），不再每批次查一次。
            display_names = self.collection_batch_display_names(batch_ids)
            batches: list[dict[str, Any]] = []
            for row, batch_id in zip(rows[:limit], batch_ids):
                sample = samples.get(batch_id)
                raw: dict[str, Any] = {}
                source_type = str(sample.source_type) if sample is not None else ""
                if sample is not None:
                    try:
                        parsed = loads(sample.raw_payload_json, {})
                        if isinstance(parsed, dict):
                            raw = parsed
                    except ValueError:
                        raw = {}
                batches.append(
                    {
                        "batch_id": batch_id,
                        "source_type": source_type,
                        "collection_channel": str(raw.get("collection_channel") or "") or "",
                        "platform": str(raw.get("source_platform") or "") or "",
                        "channel_name": display_names.get(batch_id)
                        or str(raw.get("source_title") or raw.get("title") or "")[:60],
                        "count": int(row.draft_count),
                        "first_created_at": str(row.first_created_at or ""),
                        "latest_updated_at": str(row.latest_updated_at or ""),
                    }
                )
            return batches, len(rows) > limit

    def delete_draft_batch(
        self, *, batch_id: str, workspace_id: str = "local"
    ) -> int:
        """软删整个采集批次（selection_run_id 分组）中仍待处理的草稿。

        只清草稿池内的候选（``status='draft'``）：已提交处理的草稿（processing /
        processed）是任务预检与最终店小秘表格导出的数据来源，批次删除不连带删除。

        batch_id 为空串或 ``__unassigned__``（前端未分组批次的哨兵）时，命中
        未分组草稿（selection_run_id IS NULL），与 list_drafts 的特判保持一致。
        """
        with self.database.sessions.begin() as session:
            statement = select(ProductDraftRow).where(
                ProductDraftRow.workspace_id == workspace_id,
                ProductDraftRow.status == "draft",
            )
            if batch_id and batch_id != "__unassigned__":
                statement = statement.where(ProductDraftRow.selection_run_id == batch_id)
            else:
                statement = statement.where(ProductDraftRow.selection_run_id.is_(None))
            rows = session.scalars(statement).all()
            now = utc_now()
            for row in rows:
                row.status = "deleted"
                row.updated_at = now
            return len(rows)

    def purge_expired_draft_batches(
        self, *, retention_hours: int = 72, workspace_id: str = "local"
    ) -> int:
        """软删超过保留时长（默认 72h / 3 天）仍未处理的采集候选草稿。

        清理目标只限草稿池内待处理的草稿（``status='draft'``）：已提交处理的
        草稿（processing / processed）是任务预检页与最终店小秘表格导出的数据
        来源（preview_overrides、media_contract_version），超时也不清理。

        过期判据取该批次池内草稿的**最近一次更新时间**（``max(updated_at)``）：
        命中去重的草稿被重新入池时只刷新 ``updated_at``/``selection_run_id``，
        ``created_at`` 仍是几天前的旧值，若按 ``min(created_at)`` 判定，重采产生的
        新批次会被整批误删（连同刚新建的草稿）。未分组草稿（selection_run_id
        为空）按同规则一并清理。写操作必须在 ``sessions.begin()`` 内提交，否则
        事务在会话关闭时回滚，清理不会落库。
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=retention_hours)).isoformat()
        with self.database.sessions.begin() as session:
            statement = (
                select(
                    ProductDraftRow.selection_run_id,
                    func.max(ProductDraftRow.updated_at).label("latest_updated_at"),
                )
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "draft",
                )
                .group_by(ProductDraftRow.selection_run_id)
                .having(func.max(ProductDraftRow.updated_at) < cutoff)
            )
            expired = session.execute(statement).all()
            removed = 0
            for row in expired:
                batch_id = str(row.selection_run_id) if row.selection_run_id is not None else ""
                rows = session.scalars(
                    select(ProductDraftRow).where(
                        ProductDraftRow.workspace_id == workspace_id,
                        ProductDraftRow.status == "draft",
                        ProductDraftRow.selection_run_id == batch_id
                        if batch_id
                        else ProductDraftRow.selection_run_id.is_(None),
                    )
                ).all()
                now = utc_now()
                for draft in rows:
                    draft.status = "deleted"
                    draft.updated_at = now
                removed += len(rows)
            return removed

    def drafts_revision(self, workspace_id: str = "local") -> str:
        """轻量变更指纹：仅统计仍在草稿池（status='draft'）的草稿。

        指纹 = 最近更新时间 + 条数，供前端轮询检测外部采集/入池/删除产生的
        草稿池变化。只覆盖 ``status='draft'`` 与列表口径一致：已处理草稿上
        的预览/媒体等写入不再造成无意义的全量重拉，而草稿新增、删除、状态
        流转都会改变条数或时间戳，仍能被可靠检测。命中复合索引
        (workspace_id, status, updated_at)，不做逐行回表。
        """
        with self.database.sessions() as session:
            row = session.execute(
                select(
                    func.max(ProductDraftRow.updated_at),
                    func.count(),
                ).where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "draft",
                )
            ).one()
        latest, total = row[0], int(row[1] or 0)
        return f"{latest or ''}|{total}"

    def mark_drafts_status(
        self,
        draft_ids: list[int],
        status: str,
        *,
        workspace_id: str = "local",
    ) -> list[int]:
        """批量更新草稿状态：提交处理后置 processing（草稿池立即隐藏），失败后回退 draft。"""
        with self.database.sessions.begin() as session:
            rows = session.scalars(
                select(ProductDraftRow).where(
                    ProductDraftRow.id.in_(draft_ids),
                    ProductDraftRow.workspace_id == workspace_id,
                )
            ).all()
            now = utc_now()
            for row in rows:
                row.status = status
                row.updated_at = now
            return [row.id for row in rows]

    def list_direct_channel_drafts(
        self,
        workspace_id: str = "local",
        *,
        channel: str = "direct_link",
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """列出「直接上架」的草稿（成品库直链采集来源）。

        草稿池里点「直接上架」只改 raw_payload.collection_channel，不动 status
        （这批商品本来就不需要 AI 处理，草稿池里还要能继续看到/管理），
        所以这里按 channel 读、排除已删除，状态不限。
        """
        with self.database.sessions() as session:
            rows = session.scalars(
                select(ProductDraftRow)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status != "deleted",
                    ProductDraftRow.raw_payload_json.like(f'%"{channel}"%'),
                )
                .order_by(ProductDraftRow.updated_at.desc(), ProductDraftRow.id.desc())
                .limit(max(1, int(limit)))
            ).all()
            return [
                self._draft(row)
                for row in rows
                if str(loads(row.raw_payload_json, {}).get("collection_channel") or "") == channel
            ]

    def update_draft(
        self,
        draft_id: int,
        fields: dict[str, Any],
        raw_payload: dict[str, Any],
        *,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        with self.database.sessions.begin() as session:
            row = session.get(ProductDraftRow, draft_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            for key, value in fields.items():
                setattr(row, key, value)
            row.raw_payload_json = dumps(raw_payload)
            row.updated_at = utc_now()
            session.flush()
            return self._draft(row)

    def save_draft_sku_availability(
        self,
        draft_id: int,
        payload: dict[str, Any] | None,
        *,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        """保存草稿池「SKU 规格图可用性判断」结论（覆盖写）。

        传 ``None`` 或空字典表示清空结论（回到「从未判定」）。结论的有效期不靠时间
        戳，读取侧用 ``fingerprint``（参与检测图片的 content_hash 集合）与实际图集比对。
        """
        with self.database.sessions.begin() as session:
            row = session.get(ProductDraftRow, draft_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            serialized = dumps(payload) if payload else ""
            if row.sku_availability_json != serialized:
                row.sku_availability_json = serialized
                row.updated_at = utc_now()
            session.flush()
            return self._draft(row)

    def load_draft_sku_availability(
        self,
        draft_id: int,
        *,
        workspace_id: str = "local",
    ) -> dict[str, Any]:
        """读取落库的可用性结论原始 JSON（不校验 fingerprint，校验由服务层做）。"""
        with self.database.sessions.begin() as session:
            row = session.get(ProductDraftRow, draft_id)
            if row is None or row.workspace_id != workspace_id:
                return {}
            value = loads(str(row.sku_availability_json or ""), {})
            return value if isinstance(value, dict) else {}

    def drafts_awaiting_sku_availability(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """列出「规格图还没同步完、结论处于暂缓状态」的草稿，供物化收尾后自动补判。

        只按落库 JSON 里的 ``status`` 粗筛（结论对当前图集是否仍然有效，由补判时用
        实时图集重新校验），返回 ``[{"id": int, "workspace_id": str}, ...]``。
        """
        pattern = '%"status":"' + sku_availability.STATUS_PENDING_SYNC + '"%'
        with self.database.sessions.begin() as session:
            statement = select(ProductDraftRow.id, ProductDraftRow.workspace_id).where(
                ProductDraftRow.sku_availability_json.like(pattern)
            )
            if workspace_id is not None:
                statement = statement.where(ProductDraftRow.workspace_id == workspace_id)
            statement = statement.order_by(
                ProductDraftRow.updated_at.desc(), ProductDraftRow.id.desc()
            ).limit(max(1, int(limit)))
            return [
                {"id": int(row[0]), "workspace_id": str(row[1] or "")}
                for row in session.execute(statement).all()
            ]

    def save_draft_preview_overrides(
        self,
        draft_id: int,
        overrides: dict[str, Any],
        *,
        expected_revision: int | None = None,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        """保存预检环节的覆盖数据（标题/描述/图片/核心字段），供导出最终版表格时应用。"""
        with self.database.sessions.begin() as session:
            row = session.get(ProductDraftRow, draft_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            current_revision = int(row.preview_revision or 0)
            if expected_revision is not None and current_revision != int(expected_revision):
                raise StalePreviewRevision(
                    f"preview revision conflict: expected {expected_revision}, current {current_revision}"
                )
            serialized = dumps(overrides or {})
            if row.preview_overrides_json != serialized:
                row.preview_overrides_json = serialized
                row.preview_revision = current_revision + 1
                row.updated_at = utc_now()
            session.flush()
            return self._draft(row)

    def apply_dimension_slot_patch(
        self,
        draft_id: int,
        *,
        target_slot: str,
        patch: dict[str, Any],
        base_slot_value: str,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        """Atomically merge one reviewed dimension image into the latest preview overrides.

        Unrelated title/description edits are retained.  A legacy whole-carousel edit or
        a newer edit of the same semantic slot is rejected instead of being overwritten.
        """
        slot_indexes = {
            "carousel.hero": 0,
            "carousel.detail": 1,
            "carousel.lifestyle": 2,
            "carousel.dimension_background": 3,
        }
        if target_slot not in slot_indexes or not str(patch.get("url") or "").strip():
            raise ValueError("invalid dimension image slot patch")
        with self.database.sessions.begin() as session:
            row = session.get(ProductDraftRow, draft_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            overrides = loads(row.preview_overrides_json, {})
            if not isinstance(overrides, dict):
                overrides = {}
            current_slot_value = str(base_slot_value or "").strip()
            legacy = overrides.get("carousel_images") or []
            if isinstance(legacy, list) and slot_indexes[target_slot] < len(legacy):
                current_slot_value = str(legacy[slot_indexes[target_slot]] or "").strip()
            slot_overrides = overrides.get("image_slot_overrides") or {}
            if not isinstance(slot_overrides, dict):
                slot_overrides = {}
            current_patch = slot_overrides.get(target_slot) or {}
            if isinstance(current_patch, dict) and str(current_patch.get("url") or "").strip():
                current_slot_value = str(current_patch["url"]).strip()
            if current_slot_value != str(base_slot_value or "").strip():
                raise PreviewSlotConflict("target image slot changed after dimension canvas import")

            next_patch = {"url": str(patch["url"]).strip()}
            asset_id = str(patch.get("asset_id") or "").strip()
            if asset_id:
                next_patch["asset_id"] = asset_id
            next_overrides = dict(overrides)
            next_overrides["image_slot_overrides"] = {**slot_overrides, target_slot: next_patch}
            current_revision = int(row.preview_revision or 0)
            updated = session.execute(
                update(ProductDraftRow)
                .where(
                    ProductDraftRow.id == draft_id,
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.preview_revision == current_revision,
                )
                .values(
                    preview_overrides_json=dumps(next_overrides),
                    preview_revision=current_revision + 1,
                    updated_at=utc_now(),
                )
            )
            if updated.rowcount != 1:
                raise StalePreviewRevision("preview changed while accepting dimension image")
            session.expire(row)
            session.refresh(row)
            return self._draft(row)

    def list_drafts_for_sensitive_filter(
        self, status: str = "draft", workspace_id: str = "local"
    ) -> list[dict[str, Any]]:
        """待处理草稿的标题与原始载荷，供一键敏感词剔除使用。"""
        with self.database.sessions() as session:
            statement = (
                select(ProductDraftRow)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == status,
                )
                .order_by(ProductDraftRow.id.desc())
            )
            rows = session.scalars(statement).all()
            return [self._draft(row) for row in rows]

    def delete_drafts(self, draft_ids: list[int] | None, workspace_id: str = "local") -> list[int]:
        with self.database.sessions.begin() as session:
            statement = select(ProductDraftRow).where(
                ProductDraftRow.workspace_id == workspace_id,
                ProductDraftRow.status != "deleted",
            )
            if draft_ids is not None:
                statement = statement.where(ProductDraftRow.id.in_(draft_ids))
            rows = session.scalars(statement).all()
            now = utc_now()
            for row in rows:
                row.status = "deleted"
                row.updated_at = now
            return [row.id for row in rows]

    def purge_drafts(self, draft_ids: list[int], workspace_id: str = "local") -> list[int]:
        """物理删除草稿（不可恢复），用于释放数据库空间。

        依赖 SQLite ``PRAGMA foreign_keys=ON``：删除草稿行会级联清理
        source_images / media_bindings / preview_image_assets / handoff_receipts，
        并把 task_items、combo_sources 的 draft 外键置空。
        """
        ids = list(dict.fromkeys(int(item) for item in draft_ids if int(item) > 0))
        if not ids:
            return []
        with self.database.sessions.begin() as session:
            rows = session.scalars(
                select(ProductDraftRow).where(
                    ProductDraftRow.id.in_(ids),
                    ProductDraftRow.workspace_id == workspace_id,
                )
            ).all()
            deleted = [row.id for row in rows]
            for row in rows:
                session.delete(row)
            return deleted

    def restore_drafts(self, draft_ids: list[int], workspace_id: str = "local") -> list[int]:
        """Restore a specific soft-deleted batch to the draft pool.

        Filtering by both workspace and ``deleted`` status makes repeated undo calls
        harmless and prevents an old undo action from changing an active draft.
        """
        ids = list(dict.fromkeys(int(item) for item in draft_ids if int(item) > 0))
        if not ids:
            return []
        with self.database.sessions.begin() as session:
            rows = session.scalars(
                select(ProductDraftRow).where(
                    ProductDraftRow.id.in_(ids),
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "deleted",
                )
            ).all()
            now = utc_now()
            for row in rows:
                row.status = "draft"
                row.updated_at = now
            restored = {row.id for row in rows}
            return [draft_id for draft_id in ids if draft_id in restored]

    def create_task(
        self,
        *,
        title: str,
        preflight_only: bool,
        settings: dict[str, Any],
        drafts: list[dict[str, Any]],
        idempotency_key: str | None,
        workspace_id: str = "local",
        claim_drafts: bool = False,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            if claim_drafts and drafts:
                draft_ids = list(dict.fromkeys(int(draft["id"]) for draft in drafts))
                changed = session.execute(
                    update(ProductDraftRow)
                    .where(
                        ProductDraftRow.id.in_(draft_ids),
                        ProductDraftRow.workspace_id == workspace_id,
                        ProductDraftRow.status == "draft",
                    )
                    .values(status="processing", updated_at=utc_now())
                )
                if changed.rowcount != len(draft_ids):
                    raise ValueError("所选商品中有正在处理的草稿，请勿重复提交")
            task = ProcessingTaskRow(
                workspace_id=workspace_id,
                title=title,
                status="queued",
                preflight_only=preflight_only,
                total_count=len(drafts),
                settings_json=dumps(settings),
                idempotency_key=idempotency_key or None,
            )
            session.add(task)
            session.flush()
            for draft in drafts:
                session.add(
                    ProcessingTaskItemRow(
                        task_id=task.id,
                        product_draft_id=draft["id"],
                        skc=str(draft.get("skc") or ""),
                        title=str(draft.get("title") or draft.get("product_name") or ""),
                        image_url=str(draft.get("image_url") or ""),
                    )
                )
            session.flush()
            return self._task(self._load_task(session, task.id))

    def task_by_idempotency_key(self, key: str | None, workspace_id: str = "local") -> dict[str, Any] | None:
        if not key:
            return None
        with self.database.sessions() as session:
            row = session.scalar(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.idempotency_key == key,
                )
            )
            return self._task(row) if row else None

    def get_task(self, task_id: int, workspace_id: str = "local") -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = self._load_task(session, task_id)
            if row is not None and row.workspace_id != workspace_id:
                return None
            return self._task(row) if row else None

    def get_task_meta(self, task_id: int, workspace_id: str = "local") -> dict[str, Any] | None:
        """只读任务主表，不加载 items（也不解析任何 result_json）。

        预检首屏/轮询只看状态和计数；原先走 ``get_task`` 会把整任务所有 item 的
        result_json 读出来解析，分页只缩小了响应体，没省下 DB 读取和 JSON 解析。
        """
        with self.database.sessions() as session:
            row = session.get(ProcessingTaskRow, task_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            return self._task_meta(row)

    def get_task_items_page(
        self,
        task_id: int,
        *,
        offset: int = 0,
        limit: int | None = None,
        completed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """按 id 顺序读取某页任务项（与 ``task.items`` 的顺序一致）。"""
        with self.database.sessions() as session:
            statement = select(ProcessingTaskItemRow).where(
                ProcessingTaskItemRow.task_id == int(task_id)
            )
            if completed_only:
                statement = statement.where(ProcessingTaskItemRow.status == "completed")
            statement = statement.order_by(ProcessingTaskItemRow.id).offset(
                max(0, int(offset))
            )
            if limit is not None:
                statement = statement.limit(int(limit))
            return [self._item(row) for row in session.scalars(statement).all()]

    def get_task_items_by_draft_ids(
        self,
        task_id: int,
        draft_ids: Iterable[int],
        *,
        completed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """只读取指定草稿的任务项（图片懒加载按草稿补齐用）。"""
        ids = list(dict.fromkeys(int(item) for item in draft_ids))
        if not ids:
            return []
        with self.database.sessions() as session:
            statement = select(ProcessingTaskItemRow).where(
                ProcessingTaskItemRow.task_id == int(task_id),
                ProcessingTaskItemRow.product_draft_id.in_(ids),
            )
            if completed_only:
                statement = statement.where(ProcessingTaskItemRow.status == "completed")
            rows = session.scalars(statement.order_by(ProcessingTaskItemRow.id)).all()
            return [self._item(row) for row in rows]

    def get_task_items_by_ids(
        self,
        task_id: int,
        item_ids: Iterable[int],
        *,
        completed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """只读取指定的任务项（按关键字搜索命中后用）。"""
        ids = list(dict.fromkeys(int(item) for item in item_ids))
        if not ids:
            return []
        with self.database.sessions() as session:
            statement = select(ProcessingTaskItemRow).where(
                ProcessingTaskItemRow.task_id == int(task_id),
                ProcessingTaskItemRow.id.in_(ids),
            )
            if completed_only:
                statement = statement.where(ProcessingTaskItemRow.status == "completed")
            rows = session.scalars(statement.order_by(ProcessingTaskItemRow.id)).all()
            return [self._item(row) for row in rows]

    def search_task_items(
        self,
        task_id: int,
        needle: str,
        *,
        limit: int = 500,
        completed_only: bool = False,
        match_all: bool = False,
    ) -> list[int]:
        """在库内按关键字筛任务项，返回命中的 item id（单个任务）。"""
        rows = self.search_task_items_bulk(
            [int(task_id)],
            needle,
            limit_per_task=limit,
            cancelled_task_ids=[int(task_id)] if completed_only else (),
            match_all=match_all,
        )
        return rows.get(int(task_id), [])

    def search_task_items_bulk(
        self,
        task_ids: Iterable[int],
        needle: str,
        *,
        limit_per_task: int = 2000,
        cancelled_task_ids: Iterable[int] = (),
        match_all: bool = False,
    ) -> dict[int, list[int]]:
        """在库内按关键字一次性筛**多个任务**的任务项，返回 {task_id: [item_id]}。

        搜索必须扫全量（一个任务里可能几百个商品），但不该把几百条 result_json
        读进 Python 再逐条比对 —— 那正好是「全量搜索」最贵的一步。这里把匹配
        交给 SQLite 的 JSON1：标题 / 货号 / 类目都在库里直接比。

        **一次查完所有任务**，而不是每个任务开一次会话：成品库搜索会扫几十个批次，
        按任务逐个查时 SQLAlchemy 的会话开销（每批约 6ms）比查询本身还贵。

        参数：
        - ``cancelled_task_ids``：这些任务只算 ``completed`` 的项（和预检口径一致）
        - ``match_all=True``：搜的是批次名，整个任务都算命中（与列表里 subtitle
          参与匹配的口径一致）
        """
        ids = list(dict.fromkeys(int(value) for value in task_ids))
        if not ids:
            return {}
        text_needle = str(needle or "").strip().lower()
        if not match_all and not text_needle:
            return {}

        statement = (
            select(ProcessingTaskItemRow.id, ProcessingTaskItemRow.task_id)
            .select_from(ProcessingTaskItemRow)
            .outerjoin(
                ProductDraftRow,
                ProductDraftRow.id == ProcessingTaskItemRow.product_draft_id,
            )
            .where(ProcessingTaskItemRow.task_id.in_(ids))
        )
        cancelled = [int(value) for value in cancelled_task_ids]
        if cancelled:
            statement = statement.where(
                or_(
                    ProcessingTaskItemRow.status == "completed",
                    ProcessingTaskItemRow.task_id.notin_(cancelled),
                )
            )
        if not match_all:
            # LIKE 里的 % 和 _ 是通配符：用户输入必须转义，
            # 否则搜「100%」会变成「以 100 开头」。
            escaped = (
                text_needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            result_json = ProcessingTaskItemRow.result_json
            statement = statement.where(
                or_(
                    func.lower(func.coalesce(ProcessingTaskItemRow.title, "")).like(
                        pattern, escape="\\"
                    ),
                    func.lower(_json_scalar(result_json, "$.optimized_title")).like(
                        pattern, escape="\\"
                    ),
                    func.lower(_json_scalar(result_json, "$.sku")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(ProductDraftRow.title, "")).like(
                        pattern, escape="\\"
                    ),
                    func.lower(
                        func.coalesce(
                            _json_scalar(ProductDraftRow.preview_overrides_json, "$.title"), ""
                        )
                    ).like(pattern, escape="\\"),
                    func.lower(
                        func.coalesce(
                            _json_scalar(ProductDraftRow.raw_payload_json, "$.category_path"),
                            "",
                        )
                    ).like(pattern, escape="\\"),
                    # 采集链路把类目放在 payload 顶层；手工/接口造的 payload
                    # 可能套一层 raw_payload，两种都认。
                    func.lower(
                        func.coalesce(
                            _json_scalar(
                                ProductDraftRow.raw_payload_json,
                                "$.raw_payload.category_path",
                            ),
                            "",
                        )
                    ).like(pattern, escape="\\"),
                )
            )
        with self.database.sessions() as session:
            rows = session.execute(
                statement.order_by(ProcessingTaskItemRow.id)
            ).all()
        matched: dict[int, list[int]] = {}
        cap = max(1, int(limit_per_task))
        for item_id, task_id in rows:
            bucket = matched.setdefault(int(task_id), [])
            if len(bucket) < cap:
                bucket.append(int(item_id))
        return matched

    def task_item_preview_rows(
        self,
        task_id: int,
        *,
        completed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """预检汇总用的轻量行：摘要字段由 SQLite 的 JSON1 在库内取标量。

        这样统计总数/可导出/失败数量时不需要把每条 ``result_json`` 读进 Python
        再 ``json.loads``，几百条链接的轮询开销从「解析全部结果」降到「读几个标量」。
        """
        result_json = ProcessingTaskItemRow.result_json
        json_document = func.coalesce(func.nullif(result_json, ""), "{}")
        with self.database.sessions() as session:
            statement = select(
                ProcessingTaskItemRow.id,
                ProcessingTaskItemRow.product_draft_id,
                ProcessingTaskItemRow.status,
                _json_scalar(result_json, "$.optimized_title").label("optimized_title"),
                _json_scalar(result_json, "$.status").label("result_status"),
                _json_scalar(result_json, "$.partial_result").label("partial_result"),
                _json_scalar(result_json, "$.media_integrity.ok").label("media_ok"),
                _json_scalar(
                    result_json, "$.provider_status_classes.four_grid"
                ).label("four_grid"),
                func.json_array_length(
                    json_document, "$.media_integrity.marketing.requested"
                ).label("marketing_requested_count"),
                func.json_array_length(
                    json_document, "$.media_integrity.marketing.completed"
                ).label("marketing_completed_count"),
                _json_scalar(
                    result_json, "$.media_integrity.marketing.auto_detail"
                ).label("marketing_auto_detail"),
                _json_scalar(
                    result_json, "$.media_integrity.marketing.auto_person"
                ).label("marketing_auto_person"),
            ).where(ProcessingTaskItemRow.task_id == int(task_id))
            if completed_only:
                statement = statement.where(ProcessingTaskItemRow.status == "completed")
            rows = session.execute(
                statement.order_by(ProcessingTaskItemRow.id)
            ).all()
        return [
            {
                "item_id": int(row.id),
                "product_draft_id": row.product_draft_id,
                "status": row.status,
                "optimized_title": row.optimized_title or "",
                "result_status": row.result_status or "",
                "partial_result": bool(row.partial_result),
                "media_ok": None if row.media_ok is None else bool(row.media_ok),
                "four_grid": row.four_grid or "",
                "marketing_requested_count": int(row.marketing_requested_count or 0),
                "marketing_completed_count": int(row.marketing_completed_count or 0),
                "marketing_auto_detail": row.marketing_auto_detail,
                "marketing_auto_person": row.marketing_auto_person,
            }
            for row in rows
        ]

    def get_task_items_light(self, task_id: int) -> list[dict[str, Any]]:
        """任务页轮询用的任务项：只取展示字段和失败判定的几个 JSON 标量。

        完整 ``result_json`` 里有标题/描述/提示词等大字段；任务页每秒轮询时把它们
        读出来再序列化回前端，是处理中页面卡顿的主要来源。
        """
        result_json = ProcessingTaskItemRow.result_json
        json_document = func.coalesce(func.nullif(result_json, ""), "{}")
        whitespace = (
            " \t\n\r\v\f\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
            "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
        )
        image_checks = []
        for key in ("carousel_image_paths", "detail_image_paths", "provider_original_image_paths"):
            path = f"$.{key}"
            images = func.json_each(json_document, path).table_valued("value", "type")
            image_checks.append(
                select(1)
                .select_from(images)
                .where(
                    func.json_type(json_document, path) == "array",
                    images.c.type == "text",
                    func.length(func.trim(images.c.value, whitespace)) > 0,
                )
                .correlate(ProcessingTaskItemRow)
                .exists()
            )
        with self.database.sessions() as session:
            rows = session.execute(
                select(
                    ProcessingTaskItemRow.id,
                    ProcessingTaskItemRow.task_id,
                    ProcessingTaskItemRow.product_draft_id,
                    ProcessingTaskItemRow.skc,
                    ProcessingTaskItemRow.spu,
                    ProcessingTaskItemRow.title,
                    ProcessingTaskItemRow.image_url,
                    ProcessingTaskItemRow.status,
                    ProcessingTaskItemRow.reason,
                    ProcessingTaskItemRow.created_at,
                    ProcessingTaskItemRow.updated_at,
                    _json_scalar(result_json, "$.failure_class").label("failure_class"),
                    _json_scalar(result_json, "$.retryable").label("retryable"),
                    _json_scalar(result_json, "$.operator_hint").label("operator_hint"),
                    _json_scalar(result_json, "$.debug_hint").label("debug_hint"),
                    or_(*image_checks).label("has_result_images"),
                    _json_scalar(result_json, "$.media_integrity.marketing.requested").label("marketing_requested"),
                    _json_scalar(result_json, "$.media_integrity.marketing.completed").label("marketing_completed"),
                    _json_scalar(result_json, "$.media_integrity.marketing.warnings").label("marketing_warnings"),
                )
                .where(ProcessingTaskItemRow.task_id == int(task_id))
                .order_by(ProcessingTaskItemRow.id)
            ).all()
        return [
            {
                "id": row.id,
                "item_id": row.id,
                "task_id": row.task_id,
                "product_draft_id": row.product_draft_id,
                "skc": row.skc,
                "spu": row.spu,
                "title": row.title,
                "image_url": row.image_url,
                "status": row.status,
                "reason": row.reason,
                "result": {
                    key: value
                    for key, value in (
                        ("failure_class", row.failure_class),
                        (
                            "retryable",
                            None if row.retryable is None else bool(row.retryable),
                        ),
                        ("operator_hint", row.operator_hint),
                        ("debug_hint", row.debug_hint),
                        ("has_result_images", bool(row.has_result_images)),
                        (
                            "media_integrity",
                            {
                                "marketing": {
                                    key: loads(value, [])
                                    for key, value in (
                                        ("requested", row.marketing_requested),
                                        ("completed", row.marketing_completed),
                                        ("warnings", row.marketing_warnings),
                                    )
                                    if value is not None
                                }
                            }
                            if any(value is not None for value in (
                                row.marketing_requested, row.marketing_completed, row.marketing_warnings
                            )) else None,
                        ),
                    )
                    if value not in (None, "")
                },
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
            for row in rows
        ]

    def latest_task_item_for_draft(
        self, draft_id: int, workspace_id: str = "local"
    ) -> dict[str, Any] | None:
        """某草稿最近一次处理任务项（货源页「查看处理后详情」用）。

        优先取完成项，其次取最新一条；都按更新时间倒序，避免历史失败项盖住最新结果。
        """
        with self.database.sessions() as session:
            row = session.scalars(
                select(ProcessingTaskItemRow)
                .join(ProcessingTaskRow, ProcessingTaskRow.id == ProcessingTaskItemRow.task_id)
                .where(
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskItemRow.product_draft_id == int(draft_id),
                )
                .order_by(
                    (ProcessingTaskItemRow.status == "completed").desc(),
                    ProcessingTaskItemRow.updated_at.desc(),
                    ProcessingTaskItemRow.id.desc(),
                )
                .limit(1)
            ).first()
            return self._item(row) if row is not None else None

    def latest_processed_item_by_title(
        self,
        title: str,
        workspace_id: str = "local",
        *,
        exclude_draft_id: int | None = None,
    ) -> dict[str, Any] | None:
        """按商品标题找已处理的重复草稿的最近处理项（同名回退）。

        同一商品可能被采集多次形成多条草稿，AI 只处理了其中一条。当本草稿没有
        处理记录时，回退到同名且已处理的草稿，返回其最新处理项。优先完成项，
        其次最新；``exclude_draft_id`` 用于排除自身。
        """
        normalized = (title or "").strip()
        if not normalized:
            return None
        with self.database.sessions() as session:
            conditions = [
                ProductDraftRow.workspace_id == workspace_id,
                ProductDraftRow.title == normalized,
            ]
            if exclude_draft_id is not None:
                conditions.append(ProductDraftRow.id != int(exclude_draft_id))
            row = session.execute(
                select(ProcessingTaskItemRow, ProductDraftRow.id)
                .join(ProductDraftRow, ProductDraftRow.id == ProcessingTaskItemRow.product_draft_id)
                .join(ProcessingTaskRow, ProcessingTaskRow.id == ProcessingTaskItemRow.task_id)
                .where(ProcessingTaskRow.workspace_id == workspace_id, *conditions)
                .order_by(
                    (ProcessingTaskItemRow.status == "completed").desc(),
                    ProcessingTaskItemRow.updated_at.desc(),
                    ProcessingTaskItemRow.id.desc(),
                )
                .limit(1)
            ).first()
            if row is None:
                return None
            item_row, matched_draft_id = row
            return {"draft_id": int(matched_draft_id), "item": self._item(item_row)}

    def list_tasks(
        self,
        limit: int,
        workspace_id: str = "local",
        *,
        offset: int = 0,
        date_from: str | None = None,
        date_to: str | None = None,
        marketing: bool | None = None,
        marketing_mode: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        with self.database.sessions() as session:
            filters = [ProcessingTaskRow.workspace_id == workspace_id]
            if date_from:
                filters.append(ProcessingTaskRow.created_at >= f"{date_from}T00:00:00")
            if date_to:
                filters.append(ProcessingTaskRow.created_at <= f"{date_to}T23:59:59.999999")
            if marketing is not None:
                # 精选处理任务在 settings_json 里带 marketing_images=true；这里用它把
                # 普通 AI 处理历史与精选历史彻底分开，避免两边混在一起。
                flag = ProcessingTaskRow.settings_json.like('%"marketing_images":true%')
                filters.append(flag if marketing else ~flag)
            if str(marketing_mode or "").strip().lower() == "set":
                # 套装精选历史：settings_json 里带 marketing_mode:"set"（_normalize_settings
                # 保证是规范值）。dumps 用 compact separators，LIKE 模式无空格。
                filters.append(
                    ProcessingTaskRow.settings_json.like('%"marketing_mode":"set"%')
                )
            elif str(marketing_mode or "").strip().lower() == "single":
                # 单件精选历史：老任务没有该字段，自动归单件。
                filters.append(
                    ~ProcessingTaskRow.settings_json.like('%"marketing_mode":"set"%')
                )
            total = int(
                session.scalar(select(func.count()).select_from(ProcessingTaskRow).where(*filters)) or 0
            )
            rows = session.scalars(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(*filters)
                .order_by(ProcessingTaskRow.created_at.desc(), ProcessingTaskRow.id.desc())
                .offset(max(0, int(offset)))
                .limit(limit)
            ).all()
            return [self._task(row) for row in rows], total

    def list_task_summaries(
        self,
        limit: int,
        workspace_id: str = "local",
        *,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """任务列表的轻量版：**不加载 items**（也就不解析 result_json）。

        ``list_tasks`` 会用 selectinload 把整任务的条目一起读出来 —— 历史页要那些
        数据，但「按关键字搜全库」只需要批次号/标题/状态/成功数。40 个批次时
        前者 0.15s、后者几毫秒，差的全是白读的 result_json。
        """
        with self.database.sessions() as session:
            filters = [ProcessingTaskRow.workspace_id == workspace_id]
            total = int(
                session.scalar(
                    select(func.count()).select_from(ProcessingTaskRow).where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(
                    ProcessingTaskRow.id,
                    ProcessingTaskRow.title,
                    ProcessingTaskRow.status,
                    ProcessingTaskRow.total_count,
                    ProcessingTaskRow.success_count,
                    ProcessingTaskRow.created_at,
                    ProcessingTaskRow.updated_at,
                )
                .where(*filters)
                .order_by(ProcessingTaskRow.created_at.desc(), ProcessingTaskRow.id.desc())
                .offset(max(0, int(offset)))
                .limit(max(1, int(limit)))
            ).all()
        return (
            [
                {
                    "task_id": int(row.id),
                    "title": row.title or "",
                    "status": row.status or "",
                    "total_count": int(row.total_count or 0),
                    "success_count": int(row.success_count or 0),
                    "created_at": row.created_at or "",
                    "updated_at": row.updated_at or "",
                }
                for row in rows
            ],
            total,
        )

    def latest_completed_sources_by_title(
        self,
        requests: list[dict[str, Any]],
        workspace_id: str = "local",
    ) -> dict[str, list[dict[str, Any]]]:
        """Return newest-first 1688 histories for each current SKC's real AI title."""
        requested: dict[str, dict[str, Any]] = {}
        for request in requests:
            skc = str(request.get("skc") or "").strip()
            if skc:
                requested[skc] = {
                    "skc": skc,
                    "excluded_offer_ids": {
                        str(value).strip()
                        for value in request.get("excluded_offer_ids") or ()
                        if str(value).strip()
                    },
                }
        if not requested:
            return {}

        current_titles: dict[str, tuple[str, str]] = {}
        matched: dict[str, list[dict[str, Any]]] = {}
        seen_offer_ids: dict[str, set[str]] = {}
        with self.database.sessions() as session:
            # The capture title in price verification can be truncated or
            # edited. Resolve the current SKC's newest successful AI title from
            # product-processing history instead of trusting that snapshot.
            current_rows = session.scalars(
                select(ProcessingTaskItemRow)
                .join(ProcessingTaskRow, ProcessingTaskRow.id == ProcessingTaskItemRow.task_id)
                .where(
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskItemRow.status == "completed",
                    ProcessingTaskItemRow.skc.in_(tuple(requested)),
                )
                .order_by(ProcessingTaskItemRow.updated_at.desc(), ProcessingTaskItemRow.id.desc())
            ).yield_per(200)
            for row in current_rows:
                current_skc = str(row.skc or "").strip()
                if current_skc in current_titles:
                    continue
                result = loads(row.result_json, {})
                if not isinstance(result, dict):
                    continue
                ai_title = str(result.get("optimized_title") or "").strip()
                normalized = _normalized_history_title(ai_title)
                if normalized:
                    current_titles[current_skc] = (normalized, ai_title)

            targets_by_title: dict[str, list[dict[str, Any]]] = {}
            for skc, target in requested.items():
                current_title = current_titles.get(skc)
                if current_title is None:
                    continue
                target["ai_title"] = current_title[1]
                targets_by_title.setdefault(current_title[0], []).append(target)
                matched[skc] = []
                seen_offer_ids[skc] = set()
            if not targets_by_title:
                return {}

            rows = session.scalars(
                select(ProcessingTaskItemRow)
                .join(ProcessingTaskRow, ProcessingTaskRow.id == ProcessingTaskItemRow.task_id)
                .where(
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskItemRow.status == "completed",
                )
                .order_by(ProcessingTaskItemRow.updated_at.desc(), ProcessingTaskItemRow.id.desc())
            ).yield_per(200)
            for row in rows:
                result = loads(row.result_json, {})
                if not isinstance(result, dict):
                    continue
                history_title = str(result.get("optimized_title") or "").strip()
                normalized = _normalized_history_title(history_title)
                targets = targets_by_title.get(normalized)
                if not targets:
                    continue
                source_url = str(result.get("source_url") or "").strip()
                if not _complete_1688_source_url(source_url):
                    continue
                source_offer_match = re.search(
                    r"(?:offer/|offerId=|offer_id=)(\d{3,})",
                    source_url,
                    flags=re.IGNORECASE,
                )
                source_offer_id = source_offer_match.group(1) if source_offer_match else ""
                history_skc = str(result.get("skc") or row.skc or "").strip()
                for target in targets:
                    if (
                        (history_skc and history_skc == target["skc"])
                        or source_offer_id in target["excluded_offer_ids"]
                        or source_offer_id in seen_offer_ids[target["skc"]]
                    ):
                        continue
                    seen_offer_ids[target["skc"]].add(source_offer_id)
                    matched[target["skc"]].append({
                        "source_url": source_url,
                        "history_task_id": int(row.task_id),
                        "history_item_id": int(row.id),
                        "history_skc": history_skc,
                        "matched_title": history_title,
                        "current_ai_title": target["ai_title"],
                        "updated_at": row.updated_at,
                    })
        return {skc: candidates for skc, candidates in matched.items() if candidates}

    def queued_tasks(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            statement = (
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(ProcessingTaskRow.status == "queued")
                .order_by(ProcessingTaskRow.id)
            )
            if workspace_id is not None:
                statement = statement.where(ProcessingTaskRow.workspace_id == workspace_id)
            return [self._task(row) for row in session.scalars(statement).all()]

    def active_task_summaries(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """活跃任务的轻量摘要：**不加载 items**，供顶部进度总览高频轮询使用。"""
        with self.database.sessions() as session:
            statement = (
                select(
                    ProcessingTaskRow.id,
                    ProcessingTaskRow.title,
                    ProcessingTaskRow.status,
                    ProcessingTaskRow.total_count,
                    ProcessingTaskRow.success_count,
                    ProcessingTaskRow.failed_count,
                    ProcessingTaskRow.skipped_count,
                    ProcessingTaskRow.updated_at,
                )
                .where(ProcessingTaskRow.status.in_(("queued", "running")))
                .order_by(ProcessingTaskRow.id)
            )
            if workspace_id is not None:
                statement = statement.where(ProcessingTaskRow.workspace_id == workspace_id)
            rows = session.execute(statement).all()
        return [
            {
                "id": int(row.id),
                "task_id": int(row.id),
                "title": row.title or "",
                "status": row.status or "",
                "total_count": int(row.total_count or 0),
                "success_count": int(row.success_count or 0),
                "failed_count": int(row.failed_count or 0),
                "skipped_count": int(row.skipped_count or 0),
                "updated_at": row.updated_at or "",
            }
            for row in rows
        ]

    def active_tasks(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """枚举仍在处理中的任务（queued / running），用于「关闭前取消」。"""
        with self.database.sessions() as session:
            statement = (
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(ProcessingTaskRow.status.in_(("queued", "running")))
                .order_by(ProcessingTaskRow.id)
            )
            if workspace_id is not None:
                statement = statement.where(ProcessingTaskRow.workspace_id == workspace_id)
            return [self._task(row) for row in session.scalars(statement).all()]

    def active_task_count(self, workspace_id: str | None = None) -> int:
        """统计仍在处理中的任务数量（queued / running）。"""
        with self.database.sessions() as session:
            statement = select(func.count()).select_from(ProcessingTaskRow).where(
                ProcessingTaskRow.status.in_(("queued", "running"))
            )
            if workspace_id is not None:
                statement = statement.where(ProcessingTaskRow.workspace_id == workspace_id)
            return int(session.scalar(statement) or 0)

    def recover_interrupted_tasks(self) -> list[dict[str, Any]]:
        """Turn process-lost running work into an explicit retryable terminal state."""
        recovered: list[tuple[int, str]] = []
        with self.database.sessions.begin() as session:
            tasks = session.scalars(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(ProcessingTaskRow.status == "running")
            ).all()
            now = utc_now()
            for task in tasks:
                for item in task.items:
                    if item.status not in {"pending", "running"}:
                        continue
                    item.status = "failed"
                    item.reason = "应用重启中断处理；上次调用结果不确定，请人工重试"
                    item.result_json = dumps(
                        {
                            "failure_class": "technical_retryable",
                            "retryable": True,
                            "operator_hint": "确认服务稳定后重试；系统不会自动重复付费调用",
                            "error_type": "worker_interrupted",
                        }
                    )
                    item.updated_at = now
                    if item.product_draft_id is not None:
                        draft = session.get(ProductDraftRow, item.product_draft_id)
                        if draft is not None and draft.workspace_id == task.workspace_id and draft.status == "processing":
                            draft.status = "draft"
                            draft.updated_at = now
                statuses = [item.status for item in task.items]
                task.success_count = sum(value == "completed" for value in statuses)
                task.skipped_count = sum(value == "skipped" for value in statuses)
                task.failed_count = sum(value not in {"pending", "running", "completed", "skipped"} for value in statuses)
                # 与 finish_task 同一套判定：全部条目已完成时只是收尾中断，不是部分失败。
                if task.failed_count == 0:
                    task.status = "completed"
                elif task.success_count == 0:
                    task.status = "failed"
                else:
                    task.status = "partial_failure"
                task.updated_at = now
                recovered.append((task.id, task.workspace_id))
        return [task for task_id, workspace in recovered if (task := self.get_task(task_id, workspace)) is not None]

    def enqueue_pp_diagnostic_outbox(
        self, *, report_key: str, account_id: str, remote_token: str, payload: dict[str, Any]
    ) -> None:
        """Persist product-processing terminal-state diagnostics to the local outbox.

        Idempotent by ``report_key``: re-enqueueing the same terminal state overwrites
        any earlier attempt (e.g. a failed upload) with the fresh payload and resets the
        row back to ``pending`` for the dispatcher to retry.
        """
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(ProductProcessingDiagnosticOutboxRow).where(
                    ProductProcessingDiagnosticOutboxRow.report_key == report_key
                )
            )
            now = utc_now()
            payload_json = dumps(payload)
            if row is None:
                session.add(
                    ProductProcessingDiagnosticOutboxRow(
                        report_key=report_key,
                        account_id=account_id,
                        remote_token=remote_token,
                        payload_json=payload_json,
                        status="pending",
                        attempts=0,
                        available_at=now,
                        claim_token="",
                        claimed_at="",
                        last_error="",
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.account_id = account_id
                row.remote_token = remote_token
                row.payload_json = payload_json
                row.status = "pending"
                row.attempts = 0
                row.available_at = now
                row.claim_token = ""
                row.claimed_at = ""
                row.last_error = ""
                row.updated_at = now

    def claim_pp_diagnostic_outbox(self) -> dict[str, Any] | None:
        """Atomically claim the oldest pending diagnostic row for upload.

        Reclaims rows that were left ``processing`` by a crash mid-upload (stale
        claim > 5 minutes) back to ``pending`` first, so they are not lost forever.
        """
        token = uuid4().hex
        now = utc_now()
        stale_cutoff = _iso_after(-300)
        with self.database.sessions.begin() as session:
            session.execute(
                update(ProductProcessingDiagnosticOutboxRow)
                .where(
                    ProductProcessingDiagnosticOutboxRow.status == "processing",
                    ProductProcessingDiagnosticOutboxRow.claimed_at < stale_cutoff,
                )
                .values(
                    status="pending",
                    claim_token="",
                    claimed_at="",
                    available_at=now,
                    updated_at=now,
                )
            )
            row = session.scalar(
                select(ProductProcessingDiagnosticOutboxRow)
                .where(
                    ProductProcessingDiagnosticOutboxRow.status == "pending",
                    ProductProcessingDiagnosticOutboxRow.available_at <= now,
                )
                .order_by(
                    ProductProcessingDiagnosticOutboxRow.created_at,
                    ProductProcessingDiagnosticOutboxRow.id,
                )
                .limit(1)
            )
            if row is None:
                return None
            row.status = "processing"
            row.attempts = (row.attempts or 0) + 1
            row.claim_token = token
            row.claimed_at = now
            row.updated_at = now
            session.flush()
            return {
                "report_key": row.report_key,
                "account_id": row.account_id,
                "remote_token": row.remote_token,
                "payload_json": row.payload_json,
                "claim_token": token,
                "attempts": row.attempts,
            }

    def complete_pp_diagnostic_outbox(self, *, report_key: str, claim_token: str) -> bool:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(ProductProcessingDiagnosticOutboxRow)
                .where(
                    ProductProcessingDiagnosticOutboxRow.report_key == report_key,
                    ProductProcessingDiagnosticOutboxRow.claim_token == claim_token,
                    ProductProcessingDiagnosticOutboxRow.status == "processing",
                )
                .values(
                    status="completed",
                    claim_token="",
                    claimed_at="",
                    last_error="",
                    updated_at=utc_now(),
                )
            )
            return changed.rowcount == 1

    def retry_pp_diagnostic_outbox(
        self, *, report_key: str, claim_token: str, error: str, delay_seconds: float
    ) -> bool:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(ProductProcessingDiagnosticOutboxRow)
                .where(
                    ProductProcessingDiagnosticOutboxRow.report_key == report_key,
                    ProductProcessingDiagnosticOutboxRow.claim_token == claim_token,
                    ProductProcessingDiagnosticOutboxRow.status == "processing",
                )
                .values(
                    status="pending",
                    claim_token="",
                    claimed_at="",
                    available_at=_iso_after(delay_seconds),
                    last_error=str(error)[:500],
                    updated_at=utc_now(),
                )
            )
            return changed.rowcount == 1

    def claim_task_execution(self, task_id: int, workspace_id: str = "local") -> bool:
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(ProcessingTaskRow)
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status == "queued",
                )
                .values(status="running", updated_at=utc_now())
            )
            return changed.rowcount == 1

    def fail_task_execution(self, task_id: int, reason: str, workspace_id: str = "local") -> dict[str, Any] | None:
        """Fail only unfinished items and restore their drafts after an executor crash."""
        with self.database.sessions.begin() as session:
            task = session.scalar(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                )
            )
            if task is None:
                return None
            now = utc_now()
            for item in task.items:
                if item.status not in {"pending", "running"}:
                    continue
                item.status = "failed"
                item.reason = str(reason)[:240]
                item.result_json = dumps(
                    {
                        "failure_class": "technical_retryable",
                        "retryable": True,
                        "operator_hint": "后台执行异常，修复原因后可重试",
                        "error_type": "executor_failed",
                    }
                )
                item.updated_at = now
                if item.product_draft_id is not None:
                    draft = session.get(ProductDraftRow, item.product_draft_id)
                    if draft is not None and draft.workspace_id == workspace_id and draft.status == "processing":
                        draft.status = "draft"
                        draft.updated_at = now
            statuses = [item.status for item in task.items]
            task.success_count = sum(value == "completed" for value in statuses)
            task.skipped_count = sum(value == "skipped" for value in statuses)
            task.failed_count = sum(value not in {"pending", "running", "completed", "skipped"} for value in statuses)
            # 与 finish_task 同一套判定：只要没有失败条目，就不是「部分失败」。
            # 异常可能发生在批次收尾（如自动导出/落盘），此时所有商品都已成功，
            # 旧逻辑只看 success_count != 0 就写 partial_failure，导致
            # 「成功 1 · 失败 0」却显示部分失败。
            if task.failed_count == 0:
                task.status = "completed"
            elif task.success_count == 0:
                task.status = "failed"
            else:
                task.status = "partial_failure"
            task.updated_at = now
        return self.get_task(task_id, workspace_id)

    def set_task_status(self, task_id: int, status: str, workspace_id: str = "local") -> dict[str, Any] | None:
        with self.database.sessions.begin() as session:
            row = session.get(ProcessingTaskRow, task_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            row.status = status
            row.updated_at = utc_now()
        return self.get_task(task_id, workspace_id)

    def pause_task_execution(self, task_id: int, workspace_id: str = "local") -> bool:
        """Atomically pause only an active task.

        A worker may finish between the service reading the task and persisting the
        pause request.  Restricting the transition here prevents a completed task
        from being moved backwards to ``paused`` by that race.
        """
        with self.database.sessions.begin() as session:
            changed = session.execute(
                update(ProcessingTaskRow)
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status.in_(("queued", "running")),
                )
                .values(status="paused", updated_at=utc_now())
            )
            return changed.rowcount == 1

    def mark_task_cancelled(self, task_id: int, workspace_id: str = "local") -> dict[str, Any] | None:
        """取消任务：置为终态 cancelled，并把未处理（pending/running）链接标记为失败。

        取消与暂停不同：暂停保留未处理项（pending/running）供 resume 断点续跑；
        取消是不可恢复的终态，未处理项立即标记失败（原因=用户已取消任务），
        直连计费下这些链接按 no_return 全额退款。
        """
        with self.database.sessions.begin() as session:
            task = session.scalar(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                )
            )
            if task is None:
                return None
            now = utc_now()
            for item in task.items:
                if item.status not in {"pending", "running"}:
                    continue
                item.status = "failed"
                item.reason = "用户已取消任务"
                item.result_json = dumps(
                    {
                        "failure_class": "task_control",
                        "retryable": False,
                        "operator_hint": "任务已被取消，未处理链接已释放（不会继续产生 AI 费用）",
                        "error_type": "task_cancelled",
                        "debug_hint": "用户主动取消任务；该链接未进入/未完成 AI 处理，直连计费按全额退款",
                    }
                )
                item.updated_at = now
                if item.product_draft_id is not None:
                    draft = session.get(ProductDraftRow, item.product_draft_id)
                    if draft is not None and draft.workspace_id == workspace_id and draft.status == "processing":
                        draft.status = "draft"
                        draft.updated_at = now
            statuses = [item.status for item in task.items]
            task.success_count = sum(value == "completed" for value in statuses)
            task.skipped_count = sum(value == "skipped" for value in statuses)
            task.failed_count = sum(value not in {"pending", "running", "completed", "skipped"} for value in statuses)
            task.status = "cancelled"
            task.updated_at = now
        return self.get_task(task_id, workspace_id)

    def merge_task_settings(
        self,
        task_id: int,
        workspace_id: str = "local",
        **updates: Any,
    ) -> dict[str, Any] | None:
        """Merge field updates into the task settings JSON atomically."""
        with self.database.sessions.begin() as session:
            row = session.get(ProcessingTaskRow, task_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            settings = dict(loads(row.settings_json, {}) or {})
            settings.update(updates)
            row.settings_json = dumps(settings)
            row.updated_at = utc_now()
            session.flush()
            return self._task(self._load_task(session, row.id))

    def finish_task(
        self,
        task_id: int,
        item_results: list[dict[str, Any]],
        *,
        output_file: str,
        error_report_file: str,
        video_manifest_file: str,
        workspace_id: str = "local",
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            # 先写闸门序列化 SQLite 事务，避免读取后取消、收尾又覆盖取消态。
            changed = session.execute(
                update(ProcessingTaskRow)
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status != "cancelled",
                )
                .values(status=ProcessingTaskRow.status, updated_at=ProcessingTaskRow.updated_at)
            )
            task = session.get(ProcessingTaskRow, task_id)
            if task is None or task.workspace_id != workspace_id:
                raise LookupError("product processing task not found")
            if changed.rowcount != 1:
                return self._task(self._load_task(session, task.id))
            items = {
                row.id: row
                for row in session.scalars(
                    select(ProcessingTaskItemRow).where(ProcessingTaskItemRow.task_id == task_id)
                ).all()
            }
            now = utc_now()
            for result in item_results:
                item = items[int(result["item_id"])]
                item.status = str(result["status"])
                item.reason = str(result.get("reason") or "")
                item.skc = str(result.get("skc") or item.skc)
                item.spu = str(result.get("spu") or item.spu)
                item.title = str(result.get("title") or item.title)
                item.image_url = str(result.get("image_url") or item.image_url)
                item.result_json = dumps(result.get("result") or {})
                item.updated_at = now
            statuses = [item.status for item in items.values()]
            partial_marketing_ids = {
                item.id
                for item in items.values()
                if item.status == "attention_required"
                and marketing_partial_exportable(loads(item.result_json, {}))
            }
            success_count = sum(value == "completed" for value in statuses) + len(partial_marketing_ids)
            skipped_count = sum(value == "skipped" for value in statuses)
            failed_count = sum(
                value not in {"pending", "running", "completed", "skipped"}
                for item_id, value in ((item.id, item.status) for item in items.values())
                if item_id not in partial_marketing_ids
            )
            unfinished_count = sum(value in {"pending", "running"} for value in statuses)
            task.success_count = success_count
            task.failed_count = failed_count
            task.skipped_count = skipped_count
            if unfinished_count:
                # 防御（2026-10-14）：仍有未处理条目时绝不能判「完成」。历史竞态下
                # 收尾读到被 resume 改写的 queued 会直接 finish：pending 不计失败
                # （failed_count==0）→ 任务被标 completed，未处理项在 UI 上完全消失。
                # 这里保持可恢复的暂停态，等用户「继续处理」从断点续跑。
                task.status = "paused"
            elif failed_count == 0 and not partial_marketing_ids:
                task.status = "completed"
            elif success_count == 0:
                task.status = "failed"
            else:
                task.status = "partial_failure"
            task.output_file = output_file
            task.error_report_file = error_report_file
            task.video_manifest_file = video_manifest_file
            task.updated_at = now
        task_result = self.get_task(task_id, workspace_id)
        if task_result is None:
            raise LookupError("product processing task not found")
        return task_result

    def terminal_tasks_with_unfinished_items(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """终态任务中仍残留 pending/running 条目的任务（孤儿项自愈用）。

        这些条目永远不会再被执行（任务已终态，没有任何路径会重新调度它们），
        且对应草稿卡在 processing 会拦截用户重新提交——需要自愈清理（见
        ``heal_terminal_orphan_items``）。paused/queued/running 的未处理项是
        正常断点/在途状态，不在本查询范围内。
        """
        with self.database.sessions.begin() as session:
            rows = session.execute(
                select(ProcessingTaskRow.id, ProcessingTaskRow.workspace_id)
                .join(
                    ProcessingTaskItemRow,
                    ProcessingTaskItemRow.task_id == ProcessingTaskRow.id,
                )
                .where(
                    ProcessingTaskRow.status.in_(
                        ("completed", "failed", "partial_failure", "cancelled")
                    ),
                    ProcessingTaskItemRow.status.in_(("pending", "running")),
                )
                .distinct()
                .limit(limit)
            ).all()
        tasks: list[dict[str, Any]] = []
        for task_id, workspace_id in rows:
            task = self.get_task(int(task_id), str(workspace_id))
            if task is not None:
                tasks.append(task)
        return tasks

    def heal_terminal_orphan_items(self, task_id: int, workspace_id: str = "local") -> int:
        """终态任务的孤儿未处理项：标记失败并释放草稿；返回处理的条目数。

        背景（2026-10-14）：收尾竞态曾把仍有 pending/running 条目的任务误判
        「完成」（该路径已修）。存量任务与其它异常终止场景仍可能残留孤儿项——
        它们永远不会被再执行，且草稿卡在 processing 会拦截用户重新提交。
        标记为失败后，用户可在结果页对失败项手动「重新处理」。
        """
        with self.database.sessions.begin() as session:
            task = session.scalar(
                select(ProcessingTaskRow)
                .options(selectinload(ProcessingTaskRow.items))
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status.in_(
                        ("completed", "failed", "partial_failure", "cancelled")
                    ),
                )
            )
            if task is None:
                return 0
            now = utc_now()
            healed = 0
            for item in task.items:
                if item.status not in {"pending", "running"}:
                    continue
                item.status = "failed"
                item.reason = "任务已结束时仍未处理，已自动终止"
                item.result_json = dumps(
                    {
                        "failure_class": "task_control",
                        "retryable": False,
                        "operator_hint": "任务已结束，未处理项不会自动重跑；可在结果页对失败项手动重新处理",
                        "error_type": "orphan_unprocessed",
                    }
                )
                item.updated_at = now
                healed += 1
                if item.product_draft_id is not None:
                    draft = session.get(ProductDraftRow, item.product_draft_id)
                    if (
                        draft is not None
                        and draft.workspace_id == workspace_id
                        and draft.status == "processing"
                    ):
                        draft.status = "draft"
                        draft.updated_at = now
            if healed:
                statuses = [item.status for item in task.items]
                task.success_count = sum(value == "completed" for value in statuses)
                task.skipped_count = sum(value == "skipped" for value in statuses)
                task.failed_count = sum(
                    value not in {"pending", "running", "completed", "skipped"}
                    for value in statuses
                )
                # 刻意不更新 task.updated_at：任务本身没有业务变更，避免它在
                # 历史记录里因自愈而跳动排序、被误认为"刚刚更新过"。
            return healed

    def update_item_progress(
        self,
        task_id: int,
        item_id: int,
        *,
        status: str,
        reason: str = "",
        skc: str | None = None,
        spu: str | None = None,
        title: str | None = None,
        image_url: str | None = None,
        result: dict[str, Any] | None = None,
        workspace_id: str = "local",
    ) -> dict[str, Any]:
        """持久化单个任务项的处理结果并实时刷新任务计数，供进度轮询读取。

        计数按终态分桶：completed→success，skipped→skipped，其余非 pending→failed；
        用新旧分桶差值做 O(1) 增量迁移，避免每次全表重算。
        """
        with self.database.sessions.begin() as session:
            task = session.get(ProcessingTaskRow, task_id)
            if task is None or task.workspace_id != workspace_id:
                raise LookupError("product processing task not found")
            item = session.get(ProcessingTaskItemRow, item_id)
            if item is None or item.task_id != task_id:
                raise LookupError("product processing task item not found")

            # A cancelled task is immutable. In-flight AI calls and heartbeat
            # threads may return shortly after cancellation; allowing those late
            # writes would resurrect permanently discarded items.
            if task.status == "cancelled":
                return self._task(self._load_task(session, task.id))

            def bucket(current: str | None) -> str | None:
                if current == "completed":
                    return "success"
                if current == "skipped":
                    return "skipped"
                if current in (None, "", "pending", "running"):
                    return None
                return "failed"

            old_bucket = bucket(item.status)
            item.status = str(status)
            item.reason = str(reason)
            if skc is not None:
                item.skc = str(skc)
            if spu is not None:
                item.spu = str(spu)
            if title is not None:
                item.title = str(title)
            if image_url is not None:
                item.image_url = str(image_url)
            if result is not None:
                item.result_json = dumps(result)
            item.updated_at = utc_now()
            new_bucket = bucket(item.status)
            if old_bucket != new_bucket:
                adjustment = {"success": 0, "failed": 0, "skipped": 0}
                if old_bucket is not None:
                    adjustment[old_bucket] -= 1
                if new_bucket is not None:
                    adjustment[new_bucket] += 1
                task.success_count = max(0, task.success_count + adjustment["success"])
                task.failed_count = max(0, task.failed_count + adjustment["failed"])
                task.skipped_count = max(0, task.skipped_count + adjustment["skipped"])
            task.updated_at = utc_now()
        return self.get_task(task_id, workspace_id)

    def reset_failed_items(
        self,
        task_id: int,
        workspace_id: str = "local",
        *,
        draft_ids: list[int] | None = None,
    ) -> bool:
        terminal_statuses = ("completed", "failed", "partial_failure", "cancelled")
        with self.database.sessions.begin() as session:
            # 必须在读取前取得写锁；同任务重试和新任务草稿占用在一个事务中竞争。
            locked = session.execute(
                update(ProcessingTaskRow)
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status.in_(terminal_statuses),
                )
                .values(status=ProcessingTaskRow.status, updated_at=ProcessingTaskRow.updated_at)
            )
            if locked.rowcount != 1:
                return False
            item_query = select(ProcessingTaskItemRow).where(
                ProcessingTaskItemRow.task_id == task_id,
                ProcessingTaskItemRow.status.in_(["failed", "attention_required"]),
            )
            if draft_ids:
                item_query = item_query.where(ProcessingTaskItemRow.product_draft_id.in_(draft_ids))
            items = session.scalars(item_query).all()
            if not items:
                return False
            if any(item.product_draft_id is None for item in items):
                raise ValueError("重试商品的草稿已不存在，请刷新后重试")
            target_draft_ids = list(dict.fromkeys(item.product_draft_id for item in items))
            now = utc_now()
            claimed = session.execute(
                update(ProductDraftRow)
                .where(
                    ProductDraftRow.id.in_(target_draft_ids),
                    ProductDraftRow.workspace_id == workspace_id,
                    ProductDraftRow.status == "draft",
                )
                .values(status="processing", updated_at=now)
            )
            if claimed.rowcount != len(target_draft_ids):
                raise ValueError("重试商品的草稿正在处理、已删除或不可用，请刷新后重试")
            queued = session.execute(
                update(ProcessingTaskRow)
                .where(
                    ProcessingTaskRow.id == task_id,
                    ProcessingTaskRow.workspace_id == workspace_id,
                    ProcessingTaskRow.status.in_(terminal_statuses),
                )
                .values(status="queued", updated_at=now)
            )
            if queued.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")
            for item in items:
                item.status = "pending"
                item.reason = ""
                item.result_json = "{}"
                item.updated_at = now
            statuses = session.scalars(
                select(ProcessingTaskItemRow.status).where(ProcessingTaskItemRow.task_id == task_id)
            ).all()
            task = session.get(ProcessingTaskRow, task_id)
            task.success_count = sum(value == "completed" for value in statuses)
            task.skipped_count = sum(value == "skipped" for value in statuses)
            task.failed_count = sum(value not in {"pending", "running", "completed", "skipped"} for value in statuses)
            return True

    def load_stage_receipt(
        self,
        task_id: int,
        item_id: int,
        stage: str,
        *,
        workspace_id: str = "local",
    ) -> dict[str, Any] | None:
        stage_name = str(stage).strip()
        if not stage_name:
            return None
        with self.database.sessions() as session:
            try:
                self._require_workspace_task_item(
                    session,
                    task_id=task_id,
                    item_id=item_id,
                    workspace_id=workspace_id,
                )
            except LookupError:
                return None
            row = session.scalar(
                select(ProcessingStageReceiptRow).where(
                    ProcessingStageReceiptRow.workspace_id == workspace_id,
                    ProcessingStageReceiptRow.task_item_id == item_id,
                    ProcessingStageReceiptRow.stage == stage_name,
                )
            )
            return self._stage_receipt(row) if row is not None else None

    def upsert_stage_receipt(
        self,
        task_id: int,
        item_id: int,
        stage: str,
        *,
        input_hash: str,
        output_data: Any,
        workspace_id: str = "local",
    ) -> dict[str, Any]:
        stage_name = str(stage).strip()
        stable_input_hash = str(input_hash).strip()
        if not stage_name or not stable_input_hash:
            raise ValueError("stage and input_hash are required")
        with self.database.sessions.begin() as session:
            task, _item = self._require_workspace_task_item(
                session,
                task_id=task_id,
                item_id=item_id,
                workspace_id=workspace_id,
            )
            row = session.scalar(
                select(ProcessingStageReceiptRow).where(
                    ProcessingStageReceiptRow.workspace_id == task.workspace_id,
                    ProcessingStageReceiptRow.task_item_id == item_id,
                    ProcessingStageReceiptRow.stage == stage_name,
                )
            )
            now = utc_now()
            if row is None:
                row = ProcessingStageReceiptRow(
                    workspace_id=task.workspace_id,
                    task_item_id=item_id,
                    stage=stage_name,
                    input_hash=stable_input_hash,
                    output_json=dumps(output_data),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
            else:
                row.input_hash = stable_input_hash
                row.output_json = dumps(output_data)
                row.updated_at = now
            return self._stage_receipt(row)

    def delete_invalid_stage_receipt(
        self,
        task_id: int,
        item_id: int,
        stage: str,
        *,
        expected_input_hash: str,
        workspace_id: str = "local",
    ) -> bool:
        stage_name = str(stage).strip()
        with self.database.sessions.begin() as session:
            self._require_workspace_task_item(
                session,
                task_id=task_id,
                item_id=item_id,
                workspace_id=workspace_id,
            )
            result = session.execute(
                delete(ProcessingStageReceiptRow).where(
                    ProcessingStageReceiptRow.workspace_id == workspace_id,
                    ProcessingStageReceiptRow.task_item_id == item_id,
                    ProcessingStageReceiptRow.stage == stage_name,
                    ProcessingStageReceiptRow.input_hash != str(expected_input_hash).strip(),
                )
            )
            return bool(result.rowcount)

    def delete_downstream_stage_receipts(
        self,
        task_id: int,
        item_id: int,
        downstream_stages: Iterable[str],
        *,
        workspace_id: str = "local",
    ) -> int:
        stage_names = list(
            dict.fromkeys(str(stage).strip() for stage in downstream_stages if str(stage).strip())
        )
        if not stage_names:
            return 0
        with self.database.sessions.begin() as session:
            self._require_workspace_task_item(
                session,
                task_id=task_id,
                item_id=item_id,
                workspace_id=workspace_id,
            )
            result = session.execute(
                delete(ProcessingStageReceiptRow).where(
                    ProcessingStageReceiptRow.workspace_id == workspace_id,
                    ProcessingStageReceiptRow.task_item_id == item_id,
                    ProcessingStageReceiptRow.stage.in_(stage_names),
                )
            )
            return int(result.rowcount or 0)

    def clear_task(self, task_id: int, workspace_id: str = "local") -> dict[str, Any] | None:
        with self.database.sessions.begin() as session:
            task = session.get(ProcessingTaskRow, task_id)
            if task is None or task.workspace_id != workspace_id:
                return None
            task.cleared_from_product_processing = True
            task.updated_at = utc_now()
        return self.get_task(task_id, workspace_id)

    def save_intake(
        self,
        *,
        run_id: str,
        workspace_id: str,
        status: str,
        criteria: dict[str, Any],
        counts: dict[str, int],
        errors: list[Any],
        candidate_count: int,
        created_count: int,
        skipped_count: int,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(DailySelectionIntakeRow).where(
                    DailySelectionIntakeRow.workspace_id == workspace_id,
                    DailySelectionIntakeRow.run_id == run_id,
                )
            )
            if row is None:
                row = DailySelectionIntakeRow(workspace_id=workspace_id, run_id=run_id)
                session.add(row)
            row.status = status
            row.criteria_json = dumps(criteria)
            row.counts_json = dumps(counts)
            row.errors_json = dumps(errors)
            row.candidate_count = candidate_count
            row.created_count = created_count
            row.skipped_count = skipped_count
            row.updated_at = utc_now()
            session.flush()
            return self._intake(row)

    def get_intake(self, run_id: str, workspace_id: str = "local") -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.scalar(
                select(DailySelectionIntakeRow).where(
                    DailySelectionIntakeRow.workspace_id == workspace_id,
                    DailySelectionIntakeRow.run_id == run_id,
                )
            )
            return self._intake(row) if row else None

    def prompts(self) -> dict[str, str]:
        with self.database.sessions() as session:
            return {row.key: row.custom for row in session.scalars(select(EnginePromptRow)).all()}

    def save_prompts(self, prompts: dict[str, str]) -> dict[str, str]:
        with self.database.sessions.begin() as session:
            for key, custom in prompts.items():
                row = session.get(EnginePromptRow, key)
                if row is None:
                    row = EnginePromptRow(key=key)
                    session.add(row)
                row.custom = custom
                row.updated_at = utc_now()
        return self.prompts()

    def reset_prompts(self) -> None:
        with self.database.sessions.begin() as session:
            for row in session.scalars(select(EnginePromptRow)).all():
                session.delete(row)

    # ------------------------------------------------------------------
    # 预设提示词模板（账号级多命名模板，追加指令模式）
    # ------------------------------------------------------------------

    def prompt_templates(self) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            rows = session.scalars(
                select(EnginePromptTemplateRow).order_by(EnginePromptTemplateRow.updated_at.desc())
            ).all()
            return [self._prompt_template(row) for row in rows]

    def active_prompt_template(self) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.scalar(
                select(EnginePromptTemplateRow).where(EnginePromptTemplateRow.is_active.is_(True))
            )
            return self._prompt_template(row) if row is not None else None

    def save_prompt_template(
        self,
        *,
        template_id: int | None,
        name: str,
        prompts: dict[str, str],
        activate: bool,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            if template_id is not None:
                row = session.get(EnginePromptTemplateRow, template_id)
                if row is None:
                    raise ValueError("prompt template not found")
            else:
                row = EnginePromptTemplateRow()
                session.add(row)
            row.name = str(name or "").strip() or "未命名模板"
            row.prompts_json = json.dumps(prompts, ensure_ascii=False, separators=(",", ":"))
            row.updated_at = utc_now()
            if activate:
                for other in session.scalars(select(EnginePromptTemplateRow)).all():
                    other.is_active = other.id == row.id
                row.is_active = True
            session.flush()
            return self._prompt_template(row)

    def activate_prompt_template(self, template_id: int) -> dict[str, Any] | None:
        with self.database.sessions.begin() as session:
            target = session.get(EnginePromptTemplateRow, template_id)
            if target is None:
                return None
            for row in session.scalars(select(EnginePromptTemplateRow)).all():
                row.is_active = row.id == template_id
            return self._prompt_template(target)

    def deactivate_prompt_templates(self) -> None:
        """清空所有模板的启用标记：回到只用系统默认提示词的状态。"""
        with self.database.sessions.begin() as session:
            for row in session.scalars(select(EnginePromptTemplateRow)).all():
                row.is_active = False

    def delete_prompt_template(self, template_id: int) -> bool:
        with self.database.sessions.begin() as session:
            row = session.get(EnginePromptTemplateRow, template_id)
            if row is None:
                return False
            session.delete(row)
            return True

    @staticmethod
    def _prompt_template(row: EnginePromptTemplateRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "name": row.name,
            "prompts": loads(row.prompts_json, {}),
            "is_active": bool(row.is_active),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def get_ai_stage_cache(
        self, cache_key: str, *, workspace_id: str = "local"
    ) -> dict[str, Any] | None:
        """读取阶段级 AI 调用缓存（对齐原项目 ai_stage_cache）。命中即计一次 hit_count。"""
        if not cache_key:
            return None
        with self.database.sessions.begin() as session:
            row = session.get(AiStageCacheRow, (workspace_id, cache_key))
            if row is None:
                return None
            row.hit_count = (row.hit_count or 0) + 1
            row.last_used_at = utc_now()
            return {
                "output": loads(row.output_json, None),
                "stage": row.stage,
                "created_at": row.created_at,
                "hit_count": row.hit_count,
                "model_signature": row.model_signature,
            }

    def save_ai_stage_cache(
        self,
        cache_key: str,
        *,
        workspace_id: str = "local",
        stage: str = "",
        model_signature: str = "",
        prompt_hash: str = "",
        input_hash: str = "",
        output_data: Any,
    ) -> None:
        """写入阶段级 AI 调用缓存；同 key 已存在时保留首次结果（幂等）。"""
        if not cache_key:
            return
        with self.database.sessions.begin() as session:
            row = session.get(AiStageCacheRow, (workspace_id, cache_key))
            if row is None:
                row = AiStageCacheRow(
                    workspace_id=workspace_id,
                    cache_key=cache_key,
                    stage=stage,
                    model_signature=model_signature,
                    prompt_hash=prompt_hash,
                    input_hash=input_hash,
                    output_json=dumps(output_data),
                )
                session.add(row)

    def preserve_source_images(
        self,
        *,
        task_id: int | None,
        product_draft_id: int,
        source_urls: list[str],
        detail_urls: list[str],
    ) -> list[dict[str, Any]]:
        requested = [("source", url) for url in source_urls] + [("detail", url) for url in detail_urls]
        requested = list(dict.fromkeys((kind, str(url or "").strip()) for kind, url in requested if str(url or "").strip()))
        with self.database.sessions.begin() as session:
            existing = {
                row.url: row
                for row in session.scalars(
                    select(SourceImageAssetRow).where(SourceImageAssetRow.product_draft_id == product_draft_id)
                ).all()
            }
            rows: list[SourceImageAssetRow] = []
            for kind, url in requested:
                row = existing.get(url)
                if row is None:
                    row = SourceImageAssetRow(
                        product_draft_id=product_draft_id,
                        task_id=task_id,
                        kind=kind,
                        url=url,
                    )
                    session.add(row)
                    session.flush()
                    existing[url] = row
                elif row.task_id is None:
                    row.task_id = task_id
                rows.append(row)
            return [self._source_image(row) for row in rows]

    def claimable_source_image_drafts(self, *, limit: int = 10) -> list[tuple[str, int]]:
        """仍有「待同步」源图的 (workspace_id, product_draft_id)，最新草稿优先。

        源图同步目前只在创建草稿时挂一次 FastAPI BackgroundTask，进程重启/被杀后
        排队中的任务会永久丢失（行状态停在 ``pending``）。后台补偿线程靠这里把漏掉
        的草稿重新捞回来。

        只挑仍含 ``pending`` / 租约过期 ``syncing`` 的未删除草稿：单行 ``failed``
        仍交由手动重试处理，避免对持续失败的图无限重试。
        """
        lease_expires_at = (datetime.now(timezone.utc) - self.SOURCE_IMAGE_SYNC_LEASE).isoformat()
        needs_sync = or_(
            SourceImageAssetRow.sync_status == "pending",
            and_(
                SourceImageAssetRow.sync_status == "syncing",
                or_(
                    SourceImageAssetRow.sync_claimed_at == "",
                    SourceImageAssetRow.sync_claimed_at <= lease_expires_at,
                ),
            ),
        )
        with self.database.sessions() as session:
            rows = session.execute(
                select(ProductDraftRow.workspace_id, SourceImageAssetRow.product_draft_id)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    needs_sync,
                    ProductDraftRow.status != "deleted",
                )
                .group_by(ProductDraftRow.workspace_id, SourceImageAssetRow.product_draft_id)
                .order_by(SourceImageAssetRow.product_draft_id.desc())
                .limit(limit)
            ).all()
        return [(str(row[0]), int(row[1])) for row in rows]

    def claim_syncable_source_images(
        self, product_draft_id: int, workspace_id: str = "local"
    ) -> list[dict[str, Any]]:
        claimed_at = utc_now()
        lease_expires_at = (datetime.now(timezone.utc) - self.SOURCE_IMAGE_SYNC_LEASE).isoformat()
        claimable = _claimable_source_image_condition(lease_expires_at)
        with self.database.sessions.begin() as session:
            rows = session.scalars(
                select(SourceImageAssetRow)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    SourceImageAssetRow.product_draft_id == product_draft_id,
                    claimable,
                )
                .order_by(SourceImageAssetRow.id)
            ).all()
            claimed_tokens: dict[int, str] = {}
            for row in rows:
                claim_token = uuid4().hex
                result = session.execute(
                    update(SourceImageAssetRow)
                    .where(
                        SourceImageAssetRow.id == row.id,
                        claimable,
                    )
                    .values(
                        sync_status="syncing",
                        sync_error="",
                        sync_claimed_at=claimed_at,
                        sync_claim_token=claim_token,
                    )
                )
                if result.rowcount:
                    claimed_tokens[row.id] = claim_token
            if not claimed_tokens:
                return []
            claimed = session.scalars(
                select(SourceImageAssetRow)
                .where(SourceImageAssetRow.id.in_(claimed_tokens))
                .order_by(SourceImageAssetRow.id)
            ).all()
            return [
                {**self._source_image(row), "_sync_claim_token": claimed_tokens[row.id]}
                for row in claimed
            ]

    def complete_source_image(
        self, image_id: int, local_path: str, claim_token: str, workspace_id: str = "local"
    ) -> bool:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(SourceImageAssetRow)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    SourceImageAssetRow.id == image_id,
                    ProductDraftRow.workspace_id == workspace_id,
                    SourceImageAssetRow.sync_status == "syncing",
                    SourceImageAssetRow.sync_claim_token == claim_token,
                )
            )
            if row is None:
                return False
            row.local_path = local_path
            row.sync_status = "ready"
            row.sync_error = ""
            row.sync_claimed_at = ""
            row.sync_claim_token = ""
            return True

    def fail_source_image(self, image_id: int, error: str, claim_token: str, workspace_id: str = "local") -> bool:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(SourceImageAssetRow)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    SourceImageAssetRow.id == image_id,
                    ProductDraftRow.workspace_id == workspace_id,
                    SourceImageAssetRow.sync_status == "syncing",
                    SourceImageAssetRow.sync_claim_token == claim_token,
                )
            )
            if row is None:
                return False
            row.sync_status = "failed"
            row.sync_error = (str(error).strip() or "source image synchronization failed")[:500]
            row.sync_claimed_at = ""
            row.sync_claim_token = ""
            return True

    def list_source_images(
        self,
        *,
        product_draft_id: int | None = None,
        task_id: int | None = None,
        workspace_id: str = "local",
    ) -> list[dict[str, Any]]:
        with self.database.sessions() as session:
            statement = (
                select(SourceImageAssetRow)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(ProductDraftRow.workspace_id == workspace_id)
            )
            if product_draft_id is not None:
                statement = statement.where(SourceImageAssetRow.product_draft_id == product_draft_id)
            if task_id is not None:
                statement = statement.where(SourceImageAssetRow.task_id == task_id)
            rows = session.scalars(statement.order_by(SourceImageAssetRow.id)).all()
            return [self._source_image(row) for row in rows]

    def ready_primary_source_image_paths(
        self,
        draft_ids: Iterable[int],
        *,
        workspace_id: str = "local",
    ) -> dict[int, str]:
        ids = list(dict.fromkeys(int(item) for item in draft_ids))
        if not ids:
            return {}
        with self.database.sessions() as session:
            rows = session.execute(
                select(SourceImageAssetRow.product_draft_id, SourceImageAssetRow.local_path)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    SourceImageAssetRow.product_draft_id.in_(ids),
                    SourceImageAssetRow.kind == "source",
                    SourceImageAssetRow.sync_status == "ready",
                    SourceImageAssetRow.local_path != "",
                )
                .order_by(SourceImageAssetRow.product_draft_id, SourceImageAssetRow.id)
            ).all()
            paths: dict[int, str] = {}
            for draft_id, local_path in rows:
                paths.setdefault(int(draft_id), str(local_path))
            return paths

    def primary_source_images(
        self,
        draft_ids: Iterable[int],
        *,
        workspace_id: str = "local",
    ) -> dict[int, dict[str, str]]:
        ids = list(dict.fromkeys(int(item) for item in draft_ids))
        if not ids:
            return {}
        with self.database.sessions() as session:
            rows = session.scalars(
                select(SourceImageAssetRow)
                .join(ProductDraftRow, ProductDraftRow.id == SourceImageAssetRow.product_draft_id)
                .where(
                    ProductDraftRow.workspace_id == workspace_id,
                    SourceImageAssetRow.product_draft_id.in_(ids),
                    SourceImageAssetRow.kind == "source",
                )
                .order_by(SourceImageAssetRow.product_draft_id, SourceImageAssetRow.id)
            ).all()
            images: dict[int, dict[str, str]] = {}
            for row in rows:
                images.setdefault(
                    int(row.product_draft_id),
                    {
                        "sync_status": row.sync_status,
                        "sync_error": row.sync_error,
                    },
                )
            return images

    def handoff_receipt(self, handoff_id: str, workspace_id: str) -> dict[str, Any] | None:
        with self.database.sessions() as session:
            row = session.scalar(
                select(DailySelectionHandoffReceiptRow).where(
                    DailySelectionHandoffReceiptRow.workspace_id == workspace_id,
                    DailySelectionHandoffReceiptRow.handoff_id == handoff_id,
                )
            )
            return self._handoff_receipt(row) if row else None

    def handoff_receipts(self, handoff_ids: list[str]) -> dict[str, dict[str, Any]]:
        """批量读取回执，供整批入池时一次性判定重放项。"""
        wanted = [str(value) for value in handoff_ids if value]
        if not wanted:
            return {}
        with self.database.sessions() as session:
            rows = session.scalars(
                select(DailySelectionHandoffReceiptRow).where(
                    DailySelectionHandoffReceiptRow.handoff_id.in_(wanted)
                )
            ).all()
            return {row.handoff_id: self._handoff_receipt(row) for row in rows}

    def save_handoff_receipt(
        self,
        *,
        handoff_id: str,
        idempotency_key: str,
        workspace_id: str,
        run_id: str,
        candidate_id: str,
        product_draft_id: int,
        source_status: str,
        payload_sha256: str,
    ) -> dict[str, Any]:
        with self.database.sessions.begin() as session:
            row = session.scalar(
                select(DailySelectionHandoffReceiptRow).where(
                    DailySelectionHandoffReceiptRow.handoff_id == handoff_id
                )
            )
            if row is None:
                row = DailySelectionHandoffReceiptRow(
                    handoff_id=handoff_id,
                    idempotency_key=idempotency_key,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    candidate_id=candidate_id,
                    product_draft_id=product_draft_id,
                    source_status=source_status,
                    consumer_status="consumed",
                    payload_sha256=payload_sha256,
                )
                session.add(row)
                session.flush()
            return self._handoff_receipt(row)

    @staticmethod
    def _load_task(session, task_id: int) -> ProcessingTaskRow | None:
        return session.scalar(
            select(ProcessingTaskRow)
            .options(selectinload(ProcessingTaskRow.items))
            .where(ProcessingTaskRow.id == task_id)
        )

    @staticmethod
    def _require_workspace_task_item(
        session,
        *,
        task_id: int,
        item_id: int,
        workspace_id: str,
    ) -> tuple[ProcessingTaskRow, ProcessingTaskItemRow]:
        task = session.get(ProcessingTaskRow, task_id)
        if task is None or task.workspace_id != workspace_id:
            raise LookupError("product processing task not found")
        item = session.get(ProcessingTaskItemRow, item_id)
        if item is None or item.task_id != task_id:
            raise LookupError("product processing task item not found")
        return task, item

    @staticmethod
    def _draft(row: ProductDraftRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "source_type": row.source_type,
            "source_ref": row.source_ref,
            "candidate_id": row.candidate_id,
            "selection_run_id": row.selection_run_id,
            "handoff_id": row.handoff_id,
            "handoff_idempotency_key": row.handoff_idempotency_key,
            "skc": row.skc,
            "sku": row.sku,
            "product_name": row.product_name,
            "title": row.title,
            "description": row.description,
            "image_url": row.image_url,
            "image_path": row.image_path,
            "cost": row.cost,
            "declared_price": row.declared_price,
            "status": row.status,
            "raw_payload": loads(row.raw_payload_json, {}),
            "preview_overrides": loads(row.preview_overrides_json, {}),
            "preview_revision": int(row.preview_revision or 0),
            "media_contract_version": int(row.media_contract_version or 1),
            "sku_availability_raw": str(row.sku_availability_json or ""),
            "precision_annotation": str(row.precision_annotation or ""),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _item(row: ProcessingTaskItemRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "item_id": row.id,
            "task_id": row.task_id,
            "product_draft_id": row.product_draft_id,
            "skc": row.skc,
            "spu": row.spu,
            "title": row.title,
            "image_url": row.image_url,
            "status": row.status,
            "reason": row.reason,
            "result": loads(row.result_json, {}),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def set_combo_main(self, source_id: int, workspace_id: str) -> dict[str, Any]:
        """把某张来源图设为组合主图：同 workspace 先取消其他主图标记，再设置该张。

        ``source_id`` 不存在时抛 KeyError，由 service 层转成 404。
        """
        with self.database.sessions.begin() as session:
            target = session.get(ComboSourceRow, source_id)
            if target is None or target.workspace_id != workspace_id:
                raise KeyError(source_id)
            session.execute(
                update(ComboSourceRow)
                .where(ComboSourceRow.workspace_id == workspace_id)
                .values(is_main=False)
            )
            target.is_main = True
            session.flush()
            return self._combo_source(target)

    @staticmethod
    def _combo_source(row: ComboSourceRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "source_key": row.source_key,
            "source_type": row.source_type,
            "draft_id": row.draft_id,
            "title": row.title,
            "url": row.url,
            "is_main": bool(row.is_main),
            "local_path": row.local_path,
            "created_at": row.created_at,
        }


    @staticmethod
    def _billing_attempt(row: ProductProcessingBillingAttemptRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "task_id": row.task_id,
            "item_id": row.item_id,
            "kind": row.kind,
            "feature_key": row.feature_key,
            "account_id": row.account_id,
            "attempt_ordinal": row.attempt_ordinal,
            "idempotency_key": row.idempotency_key,
            "usage_id": row.usage_id,
            "remote_status": row.remote_status,
            "desired_outcome": row.desired_outcome,
            "settlement_state": row.settlement_state,
            "last_error": row.last_error,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _stage_receipt(row: ProcessingStageReceiptRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "task_item_id": row.task_item_id,
            "stage": row.stage,
            "input_hash": row.input_hash,
            "output": loads(row.output_json, None),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @classmethod
    def _task(cls, row: ProcessingTaskRow) -> dict[str, Any]:
        return {
            **cls._task_meta(row),
            "items": [cls._item(item) for item in row.items],
        }

    @staticmethod
    def _task_meta(row: ProcessingTaskRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "task_id": row.id,
            "workspace_id": row.workspace_id,
            "title": row.title,
            "status": row.status,
            "preflight_only": row.preflight_only,
            "total_count": row.total_count,
            "success_count": row.success_count,
            "failed_count": row.failed_count,
            "skipped_count": row.skipped_count,
            "settings": loads(row.settings_json, {}),
            "idempotency_key": row.idempotency_key,
            "output_file": row.output_file,
            "error_report_file": row.error_report_file,
            "video_manifest_file": row.video_manifest_file,
            "cleared_from_product_processing": row.cleared_from_product_processing,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _intake(row: DailySelectionIntakeRow) -> dict[str, Any]:
        return {
            "workspace_id": row.workspace_id,
            "run_id": row.run_id,
            "status": row.status,
            "criteria": loads(row.criteria_json, {}),
            "counts": loads(row.counts_json, {}),
            "errors": loads(row.errors_json, []),
            "candidate_count": row.candidate_count,
            "created_count": row.created_count,
            "skipped_count": row.skipped_count,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    @staticmethod
    def _source_image(row: SourceImageAssetRow) -> dict[str, Any]:
        return {
            "id": row.id,
            "product_draft_id": row.product_draft_id,
            "task_id": row.task_id,
            "kind": row.kind,
            "url": row.url,
            "local_path": row.local_path,
            "sync_status": row.sync_status,
            "sync_error": row.sync_error,
            "created_at": row.created_at,
        }

    @staticmethod
    def _handoff_receipt(row: DailySelectionHandoffReceiptRow) -> dict[str, Any]:
        return {
            "handoff_id": row.handoff_id,
            "idempotency_key": row.idempotency_key,
            "workspace_id": row.workspace_id,
            "run_id": row.run_id,
            "candidate_id": row.candidate_id,
            "product_draft_id": row.product_draft_id,
            "source_status": row.source_status,
            "consumer_status": row.consumer_status,
            "payload_sha256": row.payload_sha256,
            "created_at": row.created_at,
        }
