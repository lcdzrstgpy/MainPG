from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注用，避免与执行器互相导入
    from .sku_redraw_service import SkuRedrawService

try:  # Pillow 是可选依赖：缺了只影响规格图规范化，不影响其余导出能力
    from PIL import Image
except ImportError:  # pragma: no cover - 无 Pillow 环境
    Image = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:  # pragma: no cover - windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # pragma: no cover - posix
    msvcrt = None  # type: ignore[assignment]

from wh_local.data_collection.public_image_fetch import FetchedPublicImage
from wh_local.runtime_logs import business_logger

from .domain.policy import (
    AI_GENERATION_FAILED_HINT,
    FAILED_LINK_OPERATOR_HINT,
    is_safe_external_url,
)
from .domain import sku_availability
from .domain import sku_redraw as sku_redraw_domain
from .domain.sku_image_crop import (
    crop_scale_reference,
    find_text_free_square,
)
from .domain.preview_images import (
    MANIFEST_KEY,
    SLOT_INDEX,
    PreviewImageManifest,
    marketing_partial_exportable,
    snapshot_hash,
    task_item_result_version,
)
from .domain.workbooks import (
    MS_KIND_APPAREL,
    MS_KIND_GENERAL,
    _dxm_export_rows,
    create_miaoshou_workbook,
    create_result_workbook,
    require_final_public_image_urls,
    variant_export_key,
    variant_grid_gaps,
)
from .infrastructure.assets import ProductProcessingAssets
from .infrastructure.database import default_storage_root
from .infrastructure.preview_image_files import validate_preview_image
from .infrastructure.preview_image_repository import (
    PreviewImageRepository,
    PreviewPublicationConflict,
    PreviewSourceNotReady,
    frozen_export_row_is_valid,
)
from .infrastructure.repository import ProductProcessingRepository
from .infrastructure.media import _normalize_reference_url
from .media_asset_service import MediaAssetService

logger = logging.getLogger(__name__)


def _normalized_image_fetcher(
    fetcher: Callable[[str], FetchedPublicImage],
) -> Callable[[str], FetchedPublicImage]:
    """下载前把 CDN 缩略管道 URL 归一化为原图，避免 50px 缩略图被放大成糊图。"""

    def _fetch(url: str) -> FetchedPublicImage:
        raw = str(url or "").strip()
        target = _normalize_reference_url(raw) or raw
        return fetcher(target)

    return _fetch

# 发布到 COS 的自动重连策略：区分瞬时网络错误（连接/DNS/超时/节点切换）与业务错误。
# 瞬时错误自动重连重试次数更多；业务错误（如空 URL）快速失败，减少无谓等待。
_PUBLISH_TRANSIENT_TOKENS = (
    "untrusted or non-public image url",  # CDN 传播中 / 节点切换后对象尚未公开可读，可重试换新 URL
    "cannot be resolved",
    "dns",
    "timed out",
    "timeout",
    "connection",
    "connect",
    "reset",
    "refused",
    "eof",
    "broken pipe",
    "remote disconnected",
    "unreachable",
    "socket",
)
_PUBLISH_TRANSIENT_MAX_ATTEMPTS = 5
_PUBLISH_FAST_MAX_ATTEMPTS = 2
_PUBLISH_RETRY_BASE_DELAY = 0.5
_PUBLISH_RETRY_MAX_DELAY = 4.0

# 规格图规范化的每链接上限：导出时把「非 1:1 / 最小边 < 800」的规格原图重编码后上传
# 图床，是整条链路里唯一按 SKU 数量线性增长的成本（下载 + 重编码 + 上传 + 存储流量）。
# 默认每个链接最多为 5 个变种保留规范化后的规格原图，其余变种一律回退商品主图，
# 既保证店小秘能整单导入，又让图床成本有上限；改成 0 即完全不做规范化（全部用主图）。
_SKU_NORMALIZE_LIMIT_PER_DRAFT = 5


class _PublishUntrustedUrlError(RuntimeError):
    """COS 返回的 URL 暂未被判定为公开可信（CDN 传播中或网络节点切换），应重试重新发布。"""


class PreviewExportInvalid(ValueError):
    """导出阶段发现不可导出的商品。

    ``errors`` 逐商品归因（含 ``product_draft_id``），供预检页定位失败链接并
    「一键剔除失败商品」后重新导出；此前只报一条无归属的错误，前端无从定位。
    """

    def __init__(self, errors: list[dict[str, Any]]):
        first = errors[0].get("message") if errors else ""
        super().__init__(str(first or "export invalid"))
        self.errors = errors


@contextlib.contextmanager
def _instance_recover_lock(directory: Path, *, timeout: float = 5.0):
    """Cross-process mutex so only one instance performs finalize recovery.

    ``default_storage_root()`` is derived from ``__file__`` rather than the
    working directory, so multiple MainPG instances launched from different
    locations share the same SQLite file. If they all ran
    ``recover_interrupted_finalize_runs`` at startup, each could reset a still
    genuinely-running finalization back to ``queued`` and re-claim it, stealing
    the run from a live worker. This lock serialises recovery to one instance.

    Yields ``True`` when the lock was acquired and ``False`` when another
    instance holds it (after a short wait); the caller skips recovery on
    ``False``.
    """
    lock_path = directory / ".preview_finalize_recover.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        acquired = False
        deadline = time.monotonic() + timeout
        if fcntl is not None:
            while not acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            try:
                yield acquired
            finally:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            # Windows byte-range lock.
            # Ensure the file has at least one byte so the [0,1) region can be
            # locked. If a peer already holds a byte-range lock on this region,
            # the write below raises PermissionError (the byte is locked). That
            # merely proves another instance holds the lock, so we swallow it and
            # fall through to the retry loop, which will report "not acquired".
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"\0")
            except OSError:
                pass
            while not acquired:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            try:
                yield acquired
            finally:
                if acquired:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _parse_sku_text_boxes(raw: Any) -> list[tuple[int, int, int, int]]:
    """解析落库的中文框公式 ``x0,y0,x1,y1|x0,y0,x1,y1``（原图像素）。"""
    boxes: list[tuple[int, int, int, int]] = []
    for chunk in str(raw or "").split("|"):
        parts = [part for part in chunk.strip().split(",") if part.strip()]
        if len(parts) != 4:
            continue
        try:
            x0, y0, x1, y1 = (int(float(part)) for part in parts)
        except (TypeError, ValueError):
            continue
        if x1 > x0 and y1 > y0:
            boxes.append((x0, y0, x1, y1))
    return boxes


def _normalize_sku_image_800(
    content: bytes,
    *,
    text_boxes: Sequence[tuple[int, int, int, int]] | None = None,
    scale_reference: float = 0.0,
    reference_short_side: int = 0,
) -> bytes | None:
    """把 SKU 规格原图规范化为 800×800 的 JPEG 字节（用于店小秘发布兜底）。

    - 有 ``text_boxes``（原图像素中文框）时：先在不含中文的区域裁出最大正方形，避开
      商品主图上的中文卖点，比整图白底补方保留更多有效画面。
    - 已是 1:1 且最小边 ≥ 800 且无需裁剪：无需规范化，返回 None，调用方沿用原图 URL，
      避免无谓重编码。
    - 否则：先按 ``reference_short_side`` 把「出图短边」统一到同一物理尺度，再居中铺白底
      补成方图，最后 LANCZOS 缩放到 800×800 输出 JPEG。
    - ``reference_short_side`` 是整条链接统一的出图短边（``scale_reference`` 是它的兼容
      写法）：各变种按同一尺度缩放（只缩不放），商品在 800×800 里的占比因此一致。
    - 解码失败 / 空字节也返回 None：调用方据此保留原图，绝不因规范化失败而丢图。
    """
    if not content:
        return None
    if Image is None:
        return None
    try:
        with Image.open(BytesIO(content)) as img:
            img.load()
            width, height = int(img.size[0]), int(img.size[1])
            if width <= 0 or height <= 0:
                return None
            square = abs(width - height) <= max(
                1, round(max(width, height) * sku_availability.SQUARE_TOLERANCE_RATIO)
            )
            rgb = img.convert("RGB")
            if text_boxes:
                crop = find_text_free_square(width, height, text_boxes)
                # 裁不下来（会切掉太多主体）就走整图白底补方，绝不裁掉半个商品。
                if crop:
                    rgb = rgb.crop(crop)
            elif square and min(width, height) >= sku_availability.MIN_SKU_IMAGE_SIZE:
                # 已是合格方图、无需裁字，且没有整条链接的统一尺度要求：原样返回，
                # 调用方沿用原图 URL，避免无谓重编码与图床开销。
                if int(reference_short_side or 0) <= 0:
                    return None
            width, height = int(rgb.size[0]), int(rgb.size[1])
            target = sku_availability.MIN_SKU_IMAGE_SIZE
            short_side = min(width, height)
            # 同链接统一尺度：所有变种先等比缩到同一「出图短边」基准，再补白成方图后统一
            # 放大到 800×800。于是每条链接里各变种的商品都落在同一像素画布上，占比一致
            # （只缩不放，避免放大后糊）。
            shared = int(reference_short_side or 0)
            if shared <= 0 and scale_reference and 0.0 < scale_reference <= 1.0:
                shared = int(round(short_side * scale_reference))
            side = max(width, height)
            if shared > 0 and short_side > shared:
                # 先补白到原图方图，再整体缩到统一基准，保证白底比例一致。
                canvas = Image.new("RGB", (side, side), (255, 255, 255))
                canvas.paste(rgb, ((side - width) // 2, (side - height) // 2))
                rgb = canvas.resize((shared, shared), Image.LANCZOS)
                side = shared
            else:
                canvas = Image.new("RGB", (side, side), (255, 255, 255))
                canvas.paste(rgb, ((side - width) // 2, (side - height) // 2))
                rgb = canvas
            final = rgb.resize((target, target), Image.LANCZOS)
            buffer = BytesIO()
            final.save(buffer, format="JPEG", quality=92)
            return buffer.getvalue()
    except Exception:  # noqa: BLE001 - 任何解码/编码失败都回退原图，不影响导出
        return None


class PreviewImageService:
    """Stable local image manifests plus deferred, idempotent COS publication."""

    def __init__(
        self,
        repository: PreviewImageRepository,
        product_repository: ProductProcessingRepository,
        assets: ProductProcessingAssets,
        publisher: Callable[[bytes, str, str, str, str], str] | None = None,
        trusted_public_url: Callable[[str], bool] | None = None,
        public_image_fetcher: Callable[[str], FetchedPublicImage] | None = None,
        max_publish_workers: int = 4,
        media_assets: MediaAssetService | None = None,
        finalize_deadline_seconds: int = 1200,
        finalize_export_timeout_seconds: int = 900,
        sku_redraw: "SkuRedrawService | None" = None,
    ):
        if not 1 <= int(max_publish_workers) <= 6:
            raise ValueError("preview publish workers must be between 1 and 6")
        self.repository = repository
        self.product_repository = product_repository
        self.assets = assets
        self.media_assets = media_assets
        self.publisher = publisher
        self.trusted_public_url = trusted_public_url or (lambda _value: False)
        if public_image_fetcher is None:
            from wh_local.data_collection.public_image_fetch import fetch_public_image

            public_image_fetcher = fetch_public_image
        self.public_image_fetcher = _normalized_image_fetcher(public_image_fetcher)
        self.max_publish_workers = int(max_publish_workers)
        # 兜底看门狗：finalize 一旦被卡住（发布循环后收尾挂起、或被吞掉的异常），
        # 心跳仍会无限续约导致任务永远停在 publishing、前端无限轮询 100%。
        # 总时长上限 finalize_deadline_seconds 到期后由心跳线程强制把任务置为
        # publish_failed；发布完成后进入「导出→生成表格→写终态」阶段会额外收紧到
        # finalize_export_timeout_seconds。注意收尾是确定性的重活（发布都成功后
        # 不应因导出慢而误判失败），故该预算是「死锁兜底上限」而非「正常完成时限」，
        # 默认 900s 足够覆盖大任务串行导出，仅在真正无进展时兜底。
        self.finalize_deadline_seconds = int(finalize_deadline_seconds)
        self.finalize_export_timeout_seconds = int(finalize_export_timeout_seconds)
        self._finalize_worker_lock = threading.Lock()
        self._finalize_workers: dict[tuple[str, str], threading.Thread] = {}
        # SKU 原图中文复核扫描线程（按 workspace+task 去重），与 finalize worker 分开管理：
        # 它只是只读检测，不持租约、不参与恢复流程。
        self._text_review_worker_lock = threading.Lock()
        self._text_review_workers: dict[tuple[str, int], threading.Thread] = {}
        # SKU 规格图「AI 重绘」执行器：只救检测不通过的原图，失败回退避让裁剪。
        self.sku_redraw = sku_redraw
        # 预检侧按任务复用同一份重绘计划（避免每张变种图都重算一遍分组）。
        self._sku_redraw_plan_cache: dict[
            tuple[str, int, int], tuple[float, list[Any]]
        ] = {}
        self._sku_redraw_plan_lock = threading.Lock()

    def require_task_draft(self, task_id: int, product_draft_id: int, workspace_id: str) -> None:
        task = self.product_repository.get_task(int(task_id), str(workspace_id))
        owned = {
            int(item["product_draft_id"])
            for item in (task or {}).get("items", [])
            if item.get("product_draft_id") is not None
        }
        if task is None or int(product_draft_id) not in owned:
            raise LookupError("preview image target does not belong to this task")

    def public_asset(
        self,
        asset: Mapping[str, Any],
        *,
        media_asset: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        media_asset_id = str(asset.get("media_asset_id") or "")
        is_proxy = bool(
            media_asset_id
            and not str(asset.get("managed_path") or "")
            and not str(asset.get("source_url") or "")
        )
        if is_proxy and self.media_assets is not None:
            return self._public_media_backed_asset(
                asset, media_asset_id, media_asset=media_asset
            )
        return {
            "id": str(asset.get("id") or ""),
            "origin": str(asset.get("origin") or "source"),
            "preview_url": self._preview_url(asset),
            "publication_status": str(asset.get("availability") or "local"),
            "public_url": self._safe_public_value(asset.get("public_url")),
            "width": int(asset.get("width") or 0),
            "height": int(asset.get("height") or 0),
            "bucket": self._bucket_for_preview_origin(str(asset.get("origin") or "")),
            "source_kind": str(asset.get("source_kind") or ""),
            "sku_id": str(asset.get("sku_id") or ""),
            "media_asset_id": media_asset_id,
            "media_status": "",
            "text_review_status": str(asset.get("text_review_status") or ""),
            "text_review_reason": str(asset.get("text_review_reason") or ""),
        }

    def _public_media_backed_asset(
        self,
        asset: Mapping[str, Any],
        media_asset_id: str,
        *,
        media_asset: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        workspace_id = str(asset.get("workspace_id") or "")
        if media_asset is None:
            media_asset = self.media_assets.get_asset(media_asset_id, workspace_id)
        if media_asset is None:
            return {
                "id": str(asset.get("id") or ""),
                "origin": str(asset.get("origin") or "source"),
                "preview_url": "",
                "publication_status": str(asset.get("availability") or "local"),
                "public_url": self._safe_public_value(asset.get("public_url")),
                "width": int(asset.get("width") or 0),
                "height": int(asset.get("height") or 0),
                "bucket": "source" if str(asset.get("source_kind") or "") else "processed",
                "source_kind": str(asset.get("source_kind") or ""),
                "sku_id": str(asset.get("sku_id") or ""),
                "media_asset_id": media_asset_id,
                "media_status": "failed",
                "text_review_status": str(asset.get("text_review_status") or ""),
                "text_review_reason": str(asset.get("text_review_reason") or ""),
            }
        media_view = self.media_assets.public_asset(media_asset)
        media_status = str(media_asset.get("status") or "pending")
        # 代理行本身永远没有 managed_path，availability 会一直停在 materializing；
        # 展示状态必须跟随底层统一素材：ready 即视为「待发布」，否则沿用自身状态。
        publication_status = "local" if media_status == "ready" else str(asset.get("availability") or "local")
        return {
            "id": str(asset.get("id") or ""),
            "origin": str(asset.get("origin") or "source"),
            "preview_url": str(media_view.get("preview_url") or ""),
            "publication_status": publication_status,
            "public_url": self._safe_public_value(asset.get("public_url")),
            "width": int(media_asset.get("width") or 0),
            "height": int(media_asset.get("height") or 0),
            "bucket": self._bucket_for_media_origin(str(media_asset.get("origin") or "")),
            "source_kind": str(asset.get("source_kind") or ""),
            "sku_id": str(asset.get("sku_id") or ""),
            "media_asset_id": media_asset_id,
            "media_status": media_status,
            "text_review_status": str(asset.get("text_review_status") or ""),
            "text_review_reason": str(asset.get("text_review_reason") or ""),
        }

    @staticmethod
    def _bucket_for_preview_origin(origin: str) -> str:
        return "source" if str(origin or "") in {"source", "remote_source"} else "processed"

    # ---- SKU 原图中文复核（Phase 1：中文检测门 + 待审核名单）----
    # 只对 source_kind="sku" 的来源资产做只读中文检测，结果写回
    # text_review_status（clear / flagged / text_check_failed，空串=尚未检测）。
    # 检测不参与、也不阻塞生成与导出链路，只在预检页给用户一份「待审核名单」。
    def start_sku_text_review(self, task_id: int, *, workspace_id: str) -> bool:
        """为任务下的 SKU 规格原图启动后台中文检测（同任务去重，立即返回）。

        OCR 单张约 3-12s，几十张会明显拖慢 finalize 主链路，故与 finalize 一样放到
        daemon 线程里跑。重复调用（例如预检页刷新）只会在无存活线程时重新起线程。
        """
        key = (str(workspace_id), int(task_id))

        def execute() -> None:
            # 先让预检首屏完成响应与首屏图片加载，再开始 OCR，避免后台扫描与首屏抢
            # CPU/文件 IO（多 SKU 时几十到上百张图）。
            time.sleep(1.5)
            try:
                self.run_sku_text_review(int(task_id), workspace_id=workspace_id)
            except Exception:  # noqa: BLE001 - 后台检测失败不得影响主流程
                logger.exception("sku text review scan failed task_id=%s", task_id)
            finally:
                with self._text_review_worker_lock:
                    self._text_review_workers.pop(key, None)

        with self._text_review_worker_lock:
            current = self._text_review_workers.get(key)
            if current is not None and current.is_alive():
                return False
            thread = threading.Thread(
                target=execute,
                name=f"pp-sku-text-review-{task_id}",
                daemon=True,
            )
            self._text_review_workers[key] = thread
            thread.start()
        return True

    def run_sku_text_review(self, task_id: int, *, workspace_id: str) -> dict[str, int]:
        """同步扫描该任务的 SKU 规格原图并落库检测结果（由后台线程调用）。"""
        from .infrastructure.ocr_gate import inspect_sku_text  # noqa: PLC0415

        assets = self.repository.list_assets_for_text_review(
            int(task_id), workspace_id, source_kind="sku"
        )
        scanned = flagged = failed = 0
        for asset in assets:
            previous = str(asset.get("text_review_status") or "")
            # 未检测（空串）或上次检测失败的重试；已 clear/flagged 的不再重复推理。
            if previous in {"clear", "flagged"}:
                continue
            content = self._read_asset_bytes_for_text_review(asset, workspace_id)
            if content is None:
                # 图尚未落本地（media 未就绪/无本地副本），保持原状态，等下次扫描重试。
                continue
            inspection = inspect_sku_text(content)
            if inspection is None:
                status, reason = "text_check_failed", "OCR 不可用或推理失败"
            elif inspection["has_chinese"]:
                status = "flagged"
                reason = "｜".join(inspection["chinese"])
            else:
                status, reason = "clear", ""
            status = status[:32]
            reason = reason[:240]
            if status == previous and reason == str(asset.get("text_review_reason") or ""):
                continue
            self.repository.update_asset_text_review(
                str(asset["id"]), workspace_id, status=status, reason=reason
            )
            scanned += 1
            if status == "flagged":
                flagged += 1
            elif status == "text_check_failed":
                failed += 1
        if scanned:
            logger.info(
                "sku text review task_id=%s: scanned=%d flagged=%d failed=%d",
                task_id,
                scanned,
                flagged,
                failed,
            )
        return {"scanned": scanned, "flagged": flagged, "failed": failed}

    def sku_text_review_progress(self, task_id: int, *, workspace_id: str) -> dict[str, int]:
        """SKU 原图中文复核进度汇总，供预检页展示「待审核」计数。"""
        assets = self.repository.list_assets_for_text_review(
            int(task_id), workspace_id, source_kind="sku"
        )
        counts = {"total": len(assets), "pending": 0, "clear": 0, "flagged": 0, "failed": 0}
        for asset in assets:
            status = str(asset.get("text_review_status") or "")
            if status == "clear":
                counts["clear"] += 1
            elif status == "flagged":
                counts["flagged"] += 1
            elif status == "text_check_failed":
                counts["failed"] += 1
            else:
                counts["pending"] += 1
        with self._text_review_worker_lock:
            worker = self._text_review_workers.get((str(workspace_id), int(task_id)))
        counts["running"] = 1 if (worker is not None and worker.is_alive()) else 0
        return counts

    def _read_asset_bytes_for_text_review(
        self, asset: Mapping[str, Any], workspace_id: str
    ) -> bytes | None:
        """读取资产本地字节用于 OCR；图尚未落本地时返回 ``None``（不报错、留待重试）。"""
        media_asset_id = str(asset.get("media_asset_id") or "")
        if media_asset_id and self.media_assets is not None:
            try:
                path, _content_type = self.media_assets.require_ready_managed_file(
                    media_asset_id, workspace_id=workspace_id
                )
                return path.read_bytes()
            except (LookupError, ValueError, OSError):
                return None
        managed = str(asset.get("managed_path") or "")
        if not managed:
            return None
        try:
            path = self.assets.require_workspace_preview_asset(
                managed, workspace_id=workspace_id
            )
            return path.read_bytes()
        except (LookupError, ValueError, OSError):
            return None

    @staticmethod
    def _bucket_for_media_origin(origin: str) -> str:
        return "source" if str(origin or "") == "remote_source" else "processed"

    @staticmethod
    def _preview_origin_for_media(origin: str) -> str:
        return {
            "remote_source": "source",
            "ai_generated": "generated",
            "local_synthesis": "composite",
            "preview_upload": "upload",
            "dimension_rendered": "dimension",
        }.get(str(origin or ""), "source")

    @staticmethod
    def _source_kind_for_role(role: str) -> str:
        return {
            "main": "main",
            "gallery": "gallery",
            "sku": "sku",
            "detail": "detail",
        }.get(str(role or ""), "")

    def media_asset_id_for_preview_url(self, value: str, workspace_id: str) -> str:
        """Resolve the unified media asset id referenced by a preview URL."""
        asset_id = self._preview_asset_id(value)
        if not asset_id:
            return ""
        asset = self.repository.get_asset(asset_id, workspace_id)
        return str(asset.get("media_asset_id") or "") if asset else ""

    def review_status_for_preview_url(self, value: str, workspace_id: str) -> str:
        """取预览 URL 对应资产的质检标记（qc_failed = 质检未过但保留的候选）。

        详情图只有质检通过才能进轮播；失败候选留在详情图清单里人工复核。
        """
        asset_id = self._preview_asset_id(value)
        if not asset_id:
            return ""
        asset = self.repository.get_asset(asset_id, workspace_id)
        return str((asset or {}).get("text_review_status") or "")

    def _unified_media_asset_id(
        self,
        workspace_id: str,
        origin: str,
        content: bytes,
        content_type: str,
    ) -> str:
        if self.media_assets is None:
            return ""
        unified = self.media_assets.register_local_asset(
            workspace_id, origin, content, content_type
        )
        return str(unified.get("id") or "")

    def register_media_proxy(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        workspace_id: str,
        media_asset_id: str,
        source_kind: str = "",
        origin: str = "source",
        sku_id: str = "",
    ) -> dict[str, Any]:
        """Register a stable, no-copy precheck proxy for one unified media asset.

        The proxy keeps ``managed_path``/``source_url`` empty so it never reads or
        writes preview bytes; content and status come from the unified asset.
        """
        media_asset_id = str(media_asset_id or "").strip()
        if not media_asset_id:
            raise ValueError("media proxy requires a media asset id")
        # One upstream asset may be bound as both main and gallery.  Preserve
        # those business roles as separate no-copy proxies so the source pool
        # never loses a category during media-id de-duplication.
        identity = (
            "media-proxy:"
            f"{str(workspace_id or '')}:{int(task_id)}:{int(product_draft_id)}:"
            f"{media_asset_id}:{str(source_kind or '').strip()}"
        )
        identity_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return self.repository.register_asset(
            workspace_id=workspace_id,
            task_id=task_id,
            product_draft_id=product_draft_id,
            origin=origin,
            identity_hash=identity_hash,
            managed_path="",
            source_url="",
            content_hash="",
            content_type="",
            byte_size=0,
            width=0,
            height=0,
            media_asset_id=media_asset_id,
            source_kind=source_kind,
            sku_id=sku_id,
        )

    def plan_media_proxy_items(
        self,
        *,
        product_draft_id: int,
        bindings: Sequence[Mapping[str, Any]],
        existing_assets: Sequence[Mapping[str, Any]],
        media_by_id: Mapping[str, Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """规划某草稿需要展示的代理（不做任何写库），供整任务一次批量注册。"""
        planned: list[dict[str, Any]] = []
        keys: set[tuple[str, str]] = set()

        def plan(media_id: str, media_asset: Mapping[str, Any], source_kind: str, sku_id: str = "") -> None:
            key = (media_id, source_kind)
            if key in keys:
                return
            keys.add(key)
            planned.append(
                {
                    "product_draft_id": int(product_draft_id),
                    "media_asset_id": media_id,
                    "source_kind": source_kind,
                    "origin": self._preview_origin_for_media(
                        str(media_asset.get("origin") or "")
                    ),
                    "sku_id": sku_id,
                }
            )

        for binding in bindings:
            media_id = str(binding.get("asset_id") or "")
            media_asset = media_by_id.get(media_id)
            if media_asset is None:
                continue
            role = str(binding.get("role") or "")
            is_source = str(media_asset.get("origin") or "") == "remote_source"
            plan(
                media_id,
                media_asset,
                self._source_kind_for_role(role) if is_source else "",
                sku_id=str(binding.get("sku_id") or ""),
            )
        for asset in existing_assets:
            media_id = str(asset.get("media_asset_id") or "")
            if not media_id:
                continue
            media_asset = media_by_id.get(media_id)
            if media_asset is None or str(media_asset.get("origin") or "") == "remote_source":
                continue
            plan(media_id, media_asset, "")
        return planned

    @staticmethod
    def _media_proxy_identity_hash(
        *,
        workspace_id: str,
        task_id: int,
        product_draft_id: int,
        media_asset_id: str,
        source_kind: str,
    ) -> str:
        identity = (
            "media-proxy:"
            f"{str(workspace_id or '')}:{int(task_id)}:{int(product_draft_id)}:"
            f"{media_asset_id}:{source_kind}"
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def media_proxy_asset_id(
        self,
        *,
        workspace_id: str,
        task_id: int,
        product_draft_id: int,
        media_asset_id: str,
        source_kind: str,
    ) -> str:
        """代理行的确定性 id（与 ``register_assets`` 的生成规则一致）。

        预检每次请求都会重放同一批代理；先用这个 id 在已读取的资产表里查一次，
        命中就直接复用，不再重复走写事务。
        """
        return str(
            uuid5(
                NAMESPACE_URL,
                "preview-asset:"
                f"{str(workspace_id or '').strip()}:{int(task_id)}:{int(product_draft_id)}:"
                + self._media_proxy_identity_hash(
                    workspace_id=str(workspace_id or "").strip(),
                    task_id=task_id,
                    product_draft_id=product_draft_id,
                    media_asset_id=media_asset_id,
                    source_kind=source_kind,
                ),
            )
        )

    def _register_media_proxy_items(
        self,
        *,
        task_id: int,
        workspace_id: str,
        items: Sequence[Mapping[str, Any]],
    ) -> dict[int, dict[tuple[str, str], dict[str, Any]]]:
        entries: list[dict[str, Any]] = []
        keys: list[tuple[int, str, str]] = []
        for item in items:
            draft_id = int(item.get("product_draft_id") or 0)
            media_asset_id = str(item.get("media_asset_id") or "").strip()
            if draft_id <= 0 or not media_asset_id:
                continue
            source_kind = str(item.get("source_kind") or "").strip()
            keys.append((draft_id, media_asset_id, source_kind))
            entries.append(
                {
                    "workspace_id": workspace_id,
                    "task_id": task_id,
                    "product_draft_id": draft_id,
                    "origin": str(item.get("origin") or "source"),
                    "identity_hash": self._media_proxy_identity_hash(
                        workspace_id=workspace_id,
                        task_id=task_id,
                        product_draft_id=draft_id,
                        media_asset_id=media_asset_id,
                        source_kind=source_kind,
                    ),
                    "managed_path": "",
                    "source_url": "",
                    "content_hash": "",
                    "content_type": "",
                    "byte_size": 0,
                    "width": 0,
                    "height": 0,
                    "media_asset_id": media_asset_id,
                    "source_kind": source_kind,
                    "sku_id": str(item.get("sku_id") or ""),
                }
            )
        rows = self.repository.register_assets(entries)
        grouped: dict[int, dict[tuple[str, str], dict[str, Any]]] = {}
        for (draft_id, media_asset_id, source_kind), row in zip(keys, rows, strict=True):
            grouped.setdefault(draft_id, {})[(media_asset_id, source_kind)] = row
        return grouped

    def register_media_proxies(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        workspace_id: str,
        items: Sequence[Mapping[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """批量注册单个草稿的 no-copy 代理：单事务完成，避免逐素材抢写锁。"""
        grouped = self._register_media_proxy_items(
            task_id=task_id,
            workspace_id=workspace_id,
            items=[
                {**item, "product_draft_id": int(product_draft_id)}
                for item in items
            ],
        )
        return grouped.get(int(product_draft_id), {})

    def register_media_proxies_for_task(
        self,
        *,
        task_id: int,
        workspace_id: str,
        items: Sequence[Mapping[str, Any]],
    ) -> dict[int, dict[tuple[str, str], dict[str, Any]]]:
        """整任务一次注册所有草稿的代理（1 个写事务）。"""
        return self._register_media_proxy_items(
            task_id=task_id,
            workspace_id=workspace_id,
            items=items,
        )

    def register_upload(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        workspace_id: str,
        filename: str,
        content_type: str,
        content: bytes,
    ) -> dict[str, Any]:
        _ = filename
        self.require_task_draft(task_id, product_draft_id, workspace_id)
        decoded = validate_preview_image(content, content_type)
        path = self.assets.save_preview_asset(
            decoded.content,
            decoded.content_hash,
            decoded.suffix,
            workspace_id=workspace_id,
        )
        media_asset_id = self._unified_media_asset_id(
            workspace_id, "preview_upload", decoded.content, decoded.content_type
        )
        row = self.repository.register_asset(
            workspace_id=workspace_id,
            task_id=task_id,
            product_draft_id=product_draft_id,
            origin="upload",
            identity_hash=decoded.content_hash,
            managed_path=str(path),
            source_url="",
            content_hash=decoded.content_hash,
            content_type=decoded.content_type,
            byte_size=len(decoded.content),
            width=decoded.width,
            height=decoded.height,
            media_asset_id=media_asset_id,
        )
        return self.public_asset(row)

    def register_generated(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        workspace_id: str,
        media: Any,
    ) -> dict[str, Any]:
        self.require_task_draft(task_id, product_draft_id, workspace_id)
        decoded = validate_preview_image(bytes(media.content), str(media.content_type or ""))
        path = self.assets.save_preview_asset(
            decoded.content,
            decoded.content_hash,
            decoded.suffix,
            workspace_id=workspace_id,
        )
        # 详情图「本地合成」（Pillow 把来源图贴进版式，provider=local-synthesis）与
        # 「实拍兜底」（provider=source-photo）都不是 AI 生成结果，必须如实标记来源，
        # 否则预检卡片会把它们误标成「AI 生成」。
        is_local_synthesis = str(getattr(media, "provider", "") or "").strip().lower() in {
            "local-synthesis",
            "local_synthesis",
            "source-photo",
        }
        media_asset_id = self._unified_media_asset_id(
            workspace_id,
            "local_synthesis" if is_local_synthesis else "ai_generated",
            decoded.content,
            decoded.content_type,
        )
        row = self.repository.register_asset(
            workspace_id=workspace_id,
            task_id=task_id,
            product_draft_id=product_draft_id,
            origin="composite" if is_local_synthesis else "generated",
            identity_hash=decoded.content_hash,
            managed_path=str(path),
            source_url="",
            content_hash=decoded.content_hash,
            content_type=decoded.content_type,
            byte_size=len(decoded.content),
            width=decoded.width,
            height=decoded.height,
            media_asset_id=media_asset_id,
        )
        # 质检未过但保留的候选：打「质检未通过」标记，前端红字提醒人工复核
        # （用户口径 2026-12-04：质检可能误判，两次不过两张都保留）。
        review_status = str(getattr(media, "review_status", "") or "").strip()
        if bool(getattr(media, "library_only", False)):
            self.media_assets.bind_asset(
                workspace_id=workspace_id,
                asset_id=media_asset_id,
                product_draft_id=product_draft_id,
                role="library",
                task_id=task_id,
                slot_id="",
            )
        if review_status:
            updated = self.repository.update_asset_text_review(
                str(row.get("id") or ""),
                workspace_id,
                status=review_status,
                reason=str(getattr(media, "review_reason", "") or ""),
            )
            if updated:
                row = updated
        return self.public_asset(row)

    def project_item_images(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        result: Mapping[str, Any],
        saved: Mapping[str, Any],
        workspace_id: str,
        media_contract_version: int = 1,
        task_owned_draft_ids: set[int] | None = None,
        preloaded_bindings: Sequence[Mapping[str, Any]] | None = None,
        preloaded_media: Mapping[str, Mapping[str, Any]] | None = None,
        preloaded_assets: Sequence[Mapping[str, Any]] | None = None,
        preloaded_proxies: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # 性能：task_preview 批量构建单个商品时，调用方已保证其归属（整个 task 的
        # items 已在该次请求内加载完毕）。此时跳过 require_task_draft 的重复全任务查询，
        # 避免大数据量下 O(N²) 的 DB 往返。仅在未提供 owned ids 时做一次归属校验。
        if task_owned_draft_ids is None:
            self.require_task_draft(task_id, product_draft_id, workspace_id)
        elif int(product_draft_id) not in task_owned_draft_ids:
            raise LookupError("preview image target does not belong to this task")
        if media_contract_version >= 2 and self.media_assets is not None:
            return self._project_item_images_v2(
                task_id=task_id,
                product_draft_id=product_draft_id,
                result=result,
                saved=saved,
                workspace_id=workspace_id,
                preloaded_bindings=preloaded_bindings,
                preloaded_media=preloaded_media,
                preloaded_assets=preloaded_assets,
                preloaded_proxies=preloaded_proxies,
            )
        existing = (
            list(preloaded_assets)
            if preloaded_assets is not None
            else self.repository.list_assets(
                product_draft_id,
                workspace_id,
                task_id=task_id,
            )
        )
        result_storage_values = {
            str(value or "").strip()
            for key in (
                "source_image_urls",
                "carousel_image_paths",
                "detail_image_paths",
            )
            for value in result.get(key) or []
            if str(value or "").strip()
        }
        result_storage_values.update(
            str(entry.get("value") or "").strip()
            for entry in result.get("image_manifest") or []
            if isinstance(entry, Mapping) and str(entry.get("value") or "").strip()
        )
        summary_value = str(result.get("grid_image_summary_path") or "").strip()
        if summary_value:
            result_storage_values.add(summary_value)
        by_preview = {
            key: asset
            for asset in existing
            for key in dict.fromkeys(
                (
                    self._preview_url(asset),
                    self._safe_public_value(asset.get("public_url")),
                )
            )
            if key
        }
        by_id = {str(asset.get("id") or ""): asset for asset in existing}

        def register(value: Any, origin: str, source_kind: str = "") -> dict[str, Any] | None:
            normalized = str(value or "").strip()
            if not normalized:
                return None
            if normalized in by_preview:
                return by_preview[normalized]
            referenced_id = self._preview_asset_id(normalized)
            if referenced_id and referenced_id in by_id:
                return by_id[referenced_id]
            if normalized.startswith("/pp-media/"):
                # Browser paths are display values, never storage authorities.
                return None
            if normalized.lower().startswith(("http://", "https://")):
                identity = hashlib.sha256(f"remote:{normalized}".encode("utf-8")).hexdigest()
                row = self.repository.register_asset(
                    workspace_id=workspace_id,
                    task_id=task_id,
                    product_draft_id=product_draft_id,
                    origin=origin,
                    identity_hash=identity,
                    managed_path="",
                    source_url=normalized,
                    content_hash="",
                    content_type="",
                    byte_size=0,
                    width=0,
                    height=0,
                    source_kind=source_kind,
                )
            else:
                if normalized not in result_storage_values:
                    # Legacy override strings are display data, not permission to
                    # read an arbitrary server-managed path.
                    return None
                try:
                    path = self.assets.require_managed_file(normalized)
                    content = path.read_bytes()
                    decoded = validate_preview_image(content, "")
                    stored = self.assets.save_preview_asset(
                        content,
                        decoded.content_hash,
                        decoded.suffix,
                        workspace_id=workspace_id,
                    )
                except (OSError, ValueError):
                    return None
                identity = decoded.content_hash
                row = self.repository.register_asset(
                    workspace_id=workspace_id,
                    task_id=task_id,
                    product_draft_id=product_draft_id,
                    origin=origin,
                    identity_hash=identity,
                    managed_path=str(stored),
                    source_url="",
                    content_hash=decoded.content_hash,
                    content_type=decoded.content_type,
                    byte_size=len(content),
                    width=decoded.width,
                    height=decoded.height,
                )
            existing.append(row)
            for key in dict.fromkeys(
                (
                    self._preview_url(row),
                    self._safe_public_value(row.get("public_url")),
                )
            ):
                if key:
                    by_preview[key] = row
            return row

        source_url_list = [
            str(value or "").strip()
            for value in result.get("source_image_urls") or []
            if str(value or "").strip()
        ]
        source_values = set(source_url_list)
        if MANIFEST_KEY in saved:
            manifest = PreviewImageManifest.from_value(saved.get(MANIFEST_KEY))
        else:
            carousel_values: list[str] = []
            semantic_values: dict[str, str] = {}
            if "carousel_images" in saved:
                carousel_values = [str(value or "").strip() for value in saved.get("carousel_images") or []]
            else:
                legacy_patches = saved.get("image_slot_overrides") or {}
                for entry in result.get("image_manifest") or []:
                    if isinstance(entry, Mapping) and entry.get("value"):
                        slot_id = str(entry.get("slot_id") or "").strip()
                        patch = (
                            legacy_patches.get(slot_id)
                            if isinstance(legacy_patches, Mapping)
                            else None
                        )
                        value = str((patch or {}).get("url") or entry["value"]).strip()
                        carousel_values.append(value)
                        if slot_id:
                            semantic_values[slot_id] = value
                if not carousel_values:
                    carousel_values = [
                        str(value or "").strip()
                        for value in result.get("carousel_image_paths") or []
                    ]
                    if isinstance(legacy_patches, Mapping):
                        for slot_id, index in SLOT_INDEX.items():
                            patch = legacy_patches.get(slot_id)
                            replacement = str((patch or {}).get("url") or "").strip()
                            if replacement and index < len(carousel_values):
                                carousel_values[index] = replacement
                                semantic_values[slot_id] = replacement
            carousel_values = list(dict.fromkeys(value for value in carousel_values if value))
            main_value = str(saved.get("main_image") or "").strip()
            if not main_value:
                main_value = carousel_values[0] if carousel_values else ""
            if main_value and main_value not in carousel_values:
                carousel_values.insert(0, main_value)
            detail_values = (
                [str(value or "").strip() for value in saved.get("detail_images") or []]
                if "detail_images" in saved
                else [str(value or "").strip() for value in result.get("detail_image_paths") or []]
            )

            def asset_id(value: str) -> str:
                row = register(value, "source" if value in source_values else "generated")
                return str((row or {}).get("id") or "")

            carousel_ids = [value for raw in carousel_values if (value := asset_id(raw))]
            detail_ids = [value for raw in detail_values if (value := asset_id(raw))]
            main_id = asset_id(main_value) if main_value else ""
            semantic_ids = {
                slot_id: identifier
                for slot_id, raw in semantic_values.items()
                if (identifier := asset_id(raw))
            }
            manifest = PreviewImageManifest(
                main_asset_id=main_id,
                carousel_asset_ids=tuple(carousel_ids),
                detail_asset_ids=tuple(detail_ids),
                semantic_asset_ids=semantic_ids,
            )

        # v1 草稿（手动采集等）没有 media contract v2 的远程源图绑定，原始来源图
        # 只存在 result.source_image_urls 里；即使未进轮播/详情，也要注册为 source
        # 预览资产，否则预检「处理前图片池」永远为空。
        for index, source_value in enumerate(source_url_list):
            register(source_value, "source", "main" if index == 0 else "gallery")

        owned = {
            asset["id"]: asset
            for asset in self.repository.list_assets(
                product_draft_id,
                workspace_id,
                task_id=task_id,
            )
        }
        preview_by_id = {asset_id: self._preview_url(asset) for asset_id, asset in owned.items()}
        # 四宫格拼图是生成链路的内部传输产物，不是可发布素材：用户只需要拆好的
        # 4 张轮播图，拼图不得出现在「AI 处理图」素材库里。
        summary_asset_id = self._preview_asset_id(summary_value) if summary_value else ""
        # v1 路径同样批量补齐媒体：否则 public_asset 会对每个代理资产逐条回表。
        media_by_id: dict[str, Mapping[str, Any]] = dict(preloaded_media or {})
        missing_v1_media = [
            media_id
            for media_id in dict.fromkeys(
                str(asset.get("media_asset_id") or "")
                for asset in owned.values()
                if str(asset.get("media_asset_id") or "")
                and not str(asset.get("managed_path") or "")
                and not str(asset.get("source_url") or "")
            )
            if media_id not in media_by_id
        ]
        if missing_v1_media and self.media_assets is not None:
            media_by_id.update(
                self.media_assets.get_assets(missing_v1_media, workspace_id)
            )
        public_assets = [
            self.public_asset(
                asset,
                media_asset=media_by_id.get(str(asset.get("media_asset_id") or "")),
            )
            for asset in owned.values()
            if not (summary_asset_id and str(asset.get("id") or "") == summary_asset_id)
        ]
        readiness = self._preview_export_readiness(result, manifest, public_assets)
        return {
            "assets": public_assets,
            "image_manifest": manifest.as_dict(),
            "main_image": preview_by_id.get(manifest.main_asset_id, ""),
            "carousel_images": [
                preview_by_id[asset_id]
                for asset_id in manifest.carousel_asset_ids
                if asset_id in preview_by_id
            ],
            "detail_images": [
                preview_by_id[asset_id]
                for asset_id in manifest.detail_asset_ids
                if asset_id in preview_by_id
            ],
            **readiness,
        }

    @staticmethod
    def lazy_export_readiness(
        result: Mapping[str, Any],
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        """懒加载媒体的链接：先用状态字段给出保守可导出结论。

        首屏只为当前页投影图片；页面翻到该链接时再拉取完整媒体并用
        ``_preview_export_readiness`` 覆盖。导出前前端会确保全部媒体已加载。
        """
        title = (
            str(result.get("optimized_title") or "").strip()
            if title is None
            else str(title or "").strip()
        )
        status = str(result.get("status") or "")
        media_integrity = result.get("media_integrity")
        processing_failed = (
            status in {"failed", "attention_required"}
            or bool(result.get("partial_result"))
            or (
                isinstance(media_integrity, Mapping)
                and media_integrity.get("ok") is False
            )
        ) and not marketing_partial_exportable(result)
        blockers: list[str] = []
        if not title:
            blockers.append("标题未生成")
        # 先算生图环节：四格回退来源图说明**我们自己的 AI 生图没成功**，
        # 这时挂「上游识别不到、请换链接」是误导 —— 换多少条链接都还是我们失败。
        grid_status = str(
            ((result.get("provider_status_classes") or {}).get("four_grid") or "")
        )
        grid_fallback = grid_status == "source_fallback"
        if processing_failed:
            if isinstance(media_integrity, Mapping) and isinstance(media_integrity.get("marketing"), Mapping):
                marketing_blockers = [str(value) for value in (media_integrity.get("blockers") or []) if str(value or "").strip()]
                blockers.extend(marketing_blockers or [str(result.get("operator_hint") or "精选图片尚未补齐或通过质检，请查看已有图片和缺失版式")])
            else:
                blockers.append(
                    AI_GENERATION_FAILED_HINT if grid_fallback else FAILED_LINK_OPERATOR_HINT
                )
        if grid_fallback:
            blockers.append("轮播图仍是来源原图，尚未经过 AI 处理")
        return {
            "exportable": bool(title) and not blockers,
            "export_blockers": blockers,
        }

    @staticmethod
    def _preview_export_readiness(
        result: Mapping[str, Any],
        manifest: PreviewImageManifest,
        assets: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Compute export readiness from the CURRENT manifest, not the old task status.

        A user can fix an incomplete item in precheck by adding images; once the
        manifest has the required slots, export becomes available again.
        """
        title = str(result.get("optimized_title") or "").strip()
        scope = set(result.get("processing_scope") or [])
        assets_by_id = {str(asset.get("id") or ""): asset for asset in assets}
        carousel_ids = [
            str(value or "")
            for value in manifest.carousel_asset_ids
            if str(value or "") in assets_by_id
        ]
        detail_ids = [
            str(value or "")
            for value in manifest.detail_asset_ids
            if str(value or "") in assets_by_id
        ]
        blockers: list[str] = []
        if not title:
            blockers.append("标题未生成")
        # 链接级失败：失败/待确认、部分产出或媒体完整性未通过时一律不可导出。
        # 前端只提交 exportable 的链接，后端 finalize/export 还会再校验一次。
        status = str(result.get("status") or "")
        media_integrity = result.get("media_integrity")
        processing_failed = (
            status in {"failed", "attention_required"}
            or bool(result.get("partial_result"))
            or (
                isinstance(media_integrity, Mapping)
                and media_integrity.get("ok") is False
            )
        ) and not marketing_partial_exportable(result)
        # 同上：四格回退来源图是我们自己的生图失败，不能归因成上游识别不到。
        grid_status = str(
            ((result.get("provider_status_classes") or {}).get("four_grid") or "")
        )
        grid_fallback = grid_status == "source_fallback"
        if processing_failed:
            if isinstance(media_integrity, Mapping) and isinstance(media_integrity.get("marketing"), Mapping):
                marketing_blockers = [str(value) for value in (media_integrity.get("blockers") or []) if str(value or "").strip()]
                blockers.extend(marketing_blockers or [str(result.get("operator_hint") or "精选图片尚未补齐或通过质检，请查看已有图片和缺失版式")])
            else:
                blockers.append(
                    AI_GENERATION_FAILED_HINT if grid_fallback else FAILED_LINK_OPERATOR_HINT
                )
        if "four_grid" in scope:
            # 至少 4 张；允许追加原尺寸图改版等额外图（第 5 张起）。
            if len(carousel_ids) < 4:
                blockers.append(f"轮播图至少需 4 张，当前 {len(carousel_ids)} 张")
            if not manifest.main_asset_id:
                blockers.append("缺少主图")
            carousel_assets = [
                assets_by_id[asset_id] for asset_id in carousel_ids
            ]
            if carousel_assets and all(
                str(asset.get("bucket") or "") == "source"
                for asset in carousel_assets
            ):
                # 不再只认 source_fallback：只要四张轮播都还是来源原图，
                # 就说明这条链接没有真正经过 AI 处理，不能导出。
                blockers.append("轮播图仍是来源原图，尚未经过 AI 处理")
            elif grid_status == "source_fallback":
                blockers.append("AI 生图未成功，当前轮播为来源图兜底")
        if "detail_images" in scope and not detail_ids:
            blockers.append("详情图未生成")
        for asset_id in [*carousel_ids, *detail_ids]:
            asset = assets_by_id.get(asset_id) or {}
            if str(asset.get("publication_status") or "") == "publish_failed":
                blockers.append("有图片发布失败，请重试发布")
                break
        return {
            "exportable": bool(title) and not blockers,
            "export_blockers": blockers,
        }

    def _project_item_images_v2(
        self,
        *,
        task_id: int,
        product_draft_id: int,
        result: Mapping[str, Any],
        saved: Mapping[str, Any],
        workspace_id: str,
        preloaded_bindings: Sequence[Mapping[str, Any]] | None = None,
        preloaded_media: Mapping[str, Mapping[str, Any]] | None = None,
        preloaded_assets: Sequence[Mapping[str, Any]] | None = None,
        preloaded_proxies: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        indexed: dict[tuple[str, str], dict[str, Any]] = {}
        proxy_id_by_media: dict[str, str] = {}
        # 来源媒体「原始 source_url → 代理 id」：供四宫格生图失败回退来源图时，
        # 把清单里没登记成素材的回退图（原始来源 URL）映射回已登记的来源代理。
        source_proxy_by_url: dict[str, str] = {}
        # 首屏批量预载：草稿的绑定/预览资产/统一媒体由 task_preview 一次取齐，
        # 这里只做内存拼装；单条调用（其它入口）仍按需查询，语义不变。
        existing_assets = list(
            preloaded_assets
            if preloaded_assets is not None
            else self.repository.list_assets(
                product_draft_id, workspace_id, task_id=task_id
            )
        )
        # 四宫格拼图（grid_image_summary / premium_image_summary）只是内部传输产物：
        # 拆好的 4 张轮播图才给用户看，拼图不能进素材库/预览清单。
        summary_media_id = self._grid_summary_media_id(result, existing_assets)
        if summary_media_id:
            existing_assets = [
                asset
                for asset in existing_assets
                if str(asset.get("media_asset_id") or "") != summary_media_id
            ]
        existing_by_id = {
            str(asset.get("id") or ""): asset for asset in existing_assets
        }
        bindings = list(
            preloaded_bindings
            if preloaded_bindings is not None
            else self.media_assets.list_bindings(
                workspace_id, product_draft_id=product_draft_id, active_only=True
            )
        )
        # 绑定是按草稿存的：旧任务生成的轮播/详情绑定不能漏进新任务，否则精选
        # 任务的素材库里会冒出上一次普通处理的四宫格。来源绑定 task_id=0 保留。
        current_task_id = int(task_id)
        bindings = [
            binding
            for binding in bindings
            if int(binding.get("task_id") or 0) in {0, current_task_id}
        ]
        bound_media_ids = {
            str(binding.get("asset_id") or "")
            for binding in bindings
            if str(binding.get("asset_id") or "")
        }
        library_only_media_ids = {
            str(asset.get("media_asset_id") or "")
            for asset in existing_assets
            if str(asset.get("media_asset_id") or "")
            and str(asset.get("text_review_status") or "") == "qc_failed"
        }
        for media_id in library_only_media_ids:
            if media_id not in bound_media_ids:
                bindings.append({
                    "asset_id": media_id, "role": "library", "slot_id": "",
                    "sort_order": 0, "sku_id": "", "task_id": current_task_id,
                })
        binding_media_ids = {
            str(binding.get("asset_id") or "")
            for binding in bindings
            if str(binding.get("asset_id") or "")
        }
        # 本任务清单直接引用的统一媒体：营销图没有 binding，只能靠清单保留。
        raw_v2 = result.get("image_manifest_v2")
        raw_v2 = raw_v2 if isinstance(raw_v2, Mapping) else {}
        referenced_media_ids = {
            str(value or "").strip()
            for value in (
                [raw_v2.get("main_asset_id")]
                + list(raw_v2.get("carousel_asset_ids") or [])
                + list(raw_v2.get("detail_asset_ids") or [])
                + list((raw_v2.get("semantic_asset_ids") or {}).values())
                + [raw_v2.get("dimension_chart_asset_id")]
            )
            if str(value or "").strip()
        }
        media_by_id: dict[str, Mapping[str, Any]] = (
            preloaded_media
            if isinstance(preloaded_media, dict)
            else dict(preloaded_media or {})
        )
        missing_media_ids = [
            media_id
            for media_id in dict.fromkeys(
                [
                    *(str(binding.get("asset_id") or "") for binding in bindings),
                    *(str(asset.get("media_asset_id") or "") for asset in existing_assets),
                    *referenced_media_ids,
                ]
            )
            if media_id and media_id not in media_by_id
        ]
        if missing_media_ids:
            media_by_id.update(
                self.media_assets.get_assets(missing_media_ids, workspace_id)
            )

        def media_for(media_id: str) -> Mapping[str, Any] | None:
            media = media_by_id.get(media_id)
            if media is None:
                media = self.media_assets.get_asset(media_id, workspace_id)
                if media is not None:
                    media_by_id[media_id] = media
            return media

        # 优先复用 task_preview 的整任务预注册结果（1 个写事务）；其它单条入口
        # 没有预注册时，再按当前草稿批量注册一次，保持原有兼容性。
        proxy_cache: dict[tuple[str, str], dict[str, Any]] = dict(preloaded_proxies or {})
        if preloaded_proxies is None:
            planned = self.plan_media_proxy_items(
                product_draft_id=product_draft_id,
                bindings=bindings,
                existing_assets=existing_assets,
                media_by_id=media_by_id,
            )
            if planned:
                proxy_cache.update(
                    self.register_media_proxies(
                        task_id=task_id,
                        product_draft_id=product_draft_id,
                        workspace_id=workspace_id,
                        items=planned,
                    )
                )

        def add_entry(
            media_id: str,
            source_kind: str,
            role: str,
            sort_order: int,
            sku_id: str = "",
        ) -> None:
            media_id = str(media_id or "").strip()
            if not media_id:
                return
            entry_key = (media_id, source_kind)
            if entry_key in indexed:
                return
            media_asset = media_for(media_id)
            if media_asset is None:
                return
            bucket = self._bucket_for_media_origin(str(media_asset.get("origin") or ""))
            proxy = proxy_cache.get(entry_key)
            if proxy is None:
                proxy = self.register_media_proxy(
                    task_id=task_id,
                    product_draft_id=product_draft_id,
                    workspace_id=workspace_id,
                    media_asset_id=media_id,
                    source_kind=source_kind,
                    origin=self._preview_origin_for_media(str(media_asset.get("origin") or "")),
                    sku_id=sku_id,
                )
                proxy_cache[entry_key] = proxy
            entry = {
                "proxy": proxy,
                "media_id": media_id,
                "bucket": bucket,
                "source_kind": source_kind,
                "role": role,
                "sort_order": sort_order,
            }
            indexed[entry_key] = entry
            proxy_id_by_media.setdefault(media_id, str(proxy["id"]))
            if bucket == "source":
                url = str(media_asset.get("source_url") or "").strip()
                if url:
                    source_proxy_by_url.setdefault(url, str(proxy["id"]))
            entries.append(entry)

        for binding in bindings:
            media_id = str(binding.get("asset_id") or "")
            media_asset = media_for(media_id)
            if media_asset is None:
                continue
            role = str(binding.get("role") or "")
            is_source = str(media_asset.get("origin") or "") == "remote_source"
            source_kind = self._source_kind_for_role(role) if is_source else ""
            add_entry(
                media_id,
                source_kind,
                role,
                int(binding.get("sort_order") or 0),
                sku_id=str(binding.get("sku_id") or ""),
            )

        # Processed media referenced by an existing preview asset (generated detail
        # images, uploads) but not yet bound still belong to the processed library.
        for asset in existing_assets:
            media_id = str(asset.get("media_asset_id") or "")
            if not media_id or (media_id, "") in indexed:
                continue
            media_asset = media_for(media_id)
            if media_asset is None or str(media_asset.get("origin") or "") == "remote_source":
                continue
            # 旧任务留下的代理行（本任务创建、底层媒体既不归本任务绑定、也不在
            # 本任务清单里）是历史泄漏，不能再当成当前任务的「AI 处理图」。
            if (
                media_id not in binding_media_ids
                and media_id not in referenced_media_ids
                and not str(asset.get("managed_path") or "")
                and not str(asset.get("source_url") or "")
            ):
                continue
            add_entry(media_id, "", "", 0)

        source_rank = {"main": 0, "gallery": 1, "sku": 2, "detail": 3}
        entries.sort(
            key=lambda entry: (
                0 if entry["bucket"] == "source" else 1,
                source_rank.get(entry["source_kind"], 99)
                if entry["bucket"] == "source"
                else entry["sort_order"],
            )
        )

        def proxy_id_for_media(media_id: str) -> str:
            return proxy_id_by_media.get(str(media_id or "").strip(), "")

        def ensure_proxy_for_media(media_id: str) -> str:
            """返回媒体对应的代理 id，没有就现注册一个。

            V2 清单可能引用尚未建立 active binding 的成品媒体（例如四宫格拆出的
            4 张轮播图）。此前映射不到就静默丢弃，导致轮播区渲染成 0 张；这里补建
            no-copy 代理，保证清单、素材库与各分区展示一致。
            """
            existing = proxy_id_for_media(media_id)
            if existing:
                return existing
            add_entry(str(media_id or "").strip(), "", "", 0)
            return proxy_id_for_media(media_id)

        proxy_by_id = {str(entry["proxy"]["id"]): entry for entry in entries}

        def resolve_saved_asset_id(saved_id: str) -> str:
            """Map a persisted precheck ID back to the current V2 proxy identity.

            Canvas acceptance and earlier manifests may store a preview-asset row
            ID (``654c..``) or a raw unified media ID, while this projection now
            serves stable no-copy proxy rows (``e388..``).  Resolving both keeps
            previously rendered AI images and dimension renders visible after a
            reload without ever guessing a file path.
            """
            saved_id = str(saved_id or "").strip()
            if not saved_id or saved_id in proxy_by_id:
                return saved_id
            # 优先用首屏批量预载的资产表，避免清单里每个 id 都单独查一次库。
            row = existing_by_id.get(saved_id)
            if row is None:
                row = self.repository.get_asset(saved_id, workspace_id)
            media_id = str((row or {}).get("media_asset_id") or "")
            if media_id:
                return proxy_id_by_media.get(media_id, "")
            return proxy_id_by_media.get(saved_id, "")

        saved_manifest: PreviewImageManifest | None = None
        # 四宫格回退时补进轮播的来源代理：这些来源素材要同步进素材库，否则保存/导出会被
        # 「来源图未加入素材库」拦截（与用户手动把来源图加进轮播的规则一致）。
        fallback_carousel_source_ids: list[str] = []
        raw_saved_manifest = saved.get(MANIFEST_KEY)
        saved_manifest_task_id = (
            raw_saved_manifest.get("task_id")
            if isinstance(raw_saved_manifest, Mapping)
            else None
        )
        if MANIFEST_KEY in saved and (
            saved_manifest_task_id is None or int(saved_manifest_task_id) == current_task_id
        ):
            saved_manifest = PreviewImageManifest.from_value(raw_saved_manifest)
            manifest = PreviewImageManifest(
                main_asset_id=resolve_saved_asset_id(saved_manifest.main_asset_id),
                carousel_asset_ids=tuple(
                    resolve_saved_asset_id(value) for value in saved_manifest.carousel_asset_ids
                ),
                detail_asset_ids=tuple(
                    resolve_saved_asset_id(value) for value in saved_manifest.detail_asset_ids
                ),
                library_asset_ids=tuple(
                    resolve_saved_asset_id(value) for value in saved_manifest.library_asset_ids
                ),
                semantic_asset_ids={
                    str(slot_id or "").strip(): resolve_saved_asset_id(value)
                    for slot_id, value in (saved_manifest.semantic_asset_ids or {}).items()
                    if str(slot_id or "").strip() and str(value or "").strip()
                },
            )
        else:
            v2 = result.get("image_manifest_v2")
            v2 = v2 if isinstance(v2, Mapping) else {}
            raw_semantics = v2.get("semantic_asset_ids") or {}
            semantic = {
                str(slot_id or "").strip(): proxy_id_for_media(asset_id)
                for slot_id, asset_id in (
                    raw_semantics.items()
                    if isinstance(raw_semantics, Mapping)
                    else ()
                )
                if str(slot_id or "").strip() and proxy_id_for_media(asset_id)
            }
            carousel = [
                proxy_id
                for value in (v2.get("carousel_asset_ids") or [])
                if (proxy_id := ensure_proxy_for_media(value))
            ]
            detail = [
                proxy_id
                for value in (v2.get("detail_asset_ids") or [])
                if (proxy_id := ensure_proxy_for_media(value))
            ]
            if not carousel:
                # 四宫格生图失败回退来源图时，result.carousel_image_paths 是原始来源 URL，
                # 从未登记为素材，故 image_manifest_v2.carousel_asset_ids 为空。按 source_url
                # 映射回已登记的来源代理，让预检轮播区如实显示这几张回退来源图（origin=来源图）。
                fallback_carousel = [
                    proxy_id
                    for value in (result.get("carousel_image_paths") or [])
                    if (
                        proxy_id := source_proxy_by_url.get(str(value or "").strip())
                    )
                ]
                carousel = list(dict.fromkeys(fallback_carousel))
                if carousel:
                    fallback_carousel_source_ids = list(carousel)
            # 绑定关系比清单更可靠：生成图已 bound 到 carousel.* / detail 时，
            # 即使 image_manifest_v2 映射失败，也要把轮播/详情补回来，避免
            # 「素材库有图、预检轮播/详情为 0」的残缺状态。
            if not carousel:
                carousel = list(
                    dict.fromkeys(
                        str(entry["proxy"]["id"])
                        for entry in sorted(
                            (
                                item
                                for item in entries
                                if str(item.get("role") or "").startswith("carousel.")
                            ),
                            key=lambda item: int(item.get("sort_order") or 0),
                        )
                    )
                )
            if not detail:
                detail = list(
                    dict.fromkeys(
                        str(entry["proxy"]["id"])
                        for entry in sorted(
                            (
                                item
                                for item in entries
                                if str(item.get("role") or "") == "detail"
                                # 来源图入库时也带 role=detail（供应商详情图），但它们是原始
                                # 素材（常含中文广告/店铺招牌），不能当成商品详情图展示。
                                # 详情图为空就让预检显示空态，由用户补图或点「更新详情图」。
                                and str(item.get("bucket") or "") == "processed"
                            ),
                            key=lambda item: int(item.get("sort_order") or 0),
                        )
                    )
                )
            main = ensure_proxy_for_media(str(v2.get("main_asset_id") or ""))
            if not main and carousel:
                main = carousel[0]
            manifest = PreviewImageManifest(
                main_asset_id=main,
                carousel_asset_ids=tuple(carousel),
                detail_asset_ids=tuple(detail),
                library_asset_ids=(),
                semantic_asset_ids=semantic,
            )

        # 补跑：已保存的 manifest 可能早于「原尺寸图改版」生成，缺少第 5 张。
        # 只按 result 的标记补这一张，不回填用户手动删除的其他图。
        chart_media_id = ""
        v2_for_chart = result.get("image_manifest_v2")
        if isinstance(v2_for_chart, Mapping):
            chart_media_id = str(v2_for_chart.get("dimension_chart_asset_id") or "").strip()
        if chart_media_id:
            chart_proxy = ensure_proxy_for_media(chart_media_id)
            if chart_proxy and chart_proxy not in manifest.carousel_asset_ids:
                manifest = PreviewImageManifest(
                    main_asset_id=manifest.main_asset_id,
                    carousel_asset_ids=(*manifest.carousel_asset_ids, chart_proxy),
                    detail_asset_ids=manifest.detail_asset_ids,
                    library_asset_ids=manifest.library_asset_ids,
                    semantic_asset_ids=manifest.semantic_asset_ids,
                )

        # The library always auto-contains every processed proxy. Source proxies
        # only appear when the operator explicitly added them (persisted as
        # library_asset_ids). This keeps the source pool read-only.
        processed_ids = [
            str(entry["proxy"]["id"])
            for entry in entries
            if entry["bucket"] == "processed" and entry["role"] != "library"
        ]
        source_id_set = {
            str(entry["proxy"]["id"]) for entry in entries if entry["bucket"] == "source"
        }
        library_only_ids = [
            str(entry["proxy"]["id"])
            for entry in entries
            if entry["bucket"] == "processed" and entry["role"] == "library"
        ]
        library_ids = processed_ids + library_only_ids + [
            asset_id for asset_id in manifest.library_asset_ids if asset_id in source_id_set
        ]
        for asset_id in fallback_carousel_source_ids:
            if asset_id not in library_ids:
                library_ids.append(asset_id)
        manifest = PreviewImageManifest(
            main_asset_id=manifest.main_asset_id,
            carousel_asset_ids=manifest.carousel_asset_ids,
            detail_asset_ids=manifest.detail_asset_ids,
            library_asset_ids=tuple(library_ids),
            semantic_asset_ids=manifest.semantic_asset_ids,
        )

        # V2 预检资产由无字节 proxy 行拼装，proxy 本身不保存质检标记；详情图
        # 「质检未通过但保留候选」的红字状态写在原生成资产行上，这里按 media id
        # 合并回来，否则预检页永远看不到「质检未通过」提醒。
        review_by_media: dict[str, tuple[str, str]] = {}
        for asset in existing_assets:
            media_id = str(asset.get("media_asset_id") or "")
            status = str(asset.get("text_review_status") or "")
            if not media_id or not status or media_id in review_by_media:
                continue
            review_by_media[media_id] = (
                status,
                str(asset.get("text_review_reason") or ""),
            )
        confirmed_by_media = {
            str(acceptance.get("media_asset_id") or ""): str(acceptance["confirmed_at"])
            for acceptance in (saved.get("qc_user_acceptances") or [])
            if isinstance(acceptance, Mapping) and acceptance.get("confirmed_at")
        } if saved_manifest_task_id == current_task_id else {}
        live_ids = set(manifest.live_asset_ids())
        public_assets: list[dict[str, Any]] = []
        for entry in entries:
            asset_view = self.public_asset(
                entry["proxy"],
                media_asset=media_by_id.get(str(entry["media_id"])),
            )
            review = review_by_media.get(str(entry["media_id"]))
            if review:
                asset_view["text_review_status"] = review[0]
                asset_view["text_review_reason"] = review[1]
            confirmed_at = confirmed_by_media.get(str(entry["media_id"]), "")
            accepted = bool(
                confirmed_at and review and review[0] == "qc_failed"
                and str(asset_view["id"]) in live_ids
            )
            asset_view["qc_user_accepted"] = accepted
            asset_view["qc_user_accepted_at"] = confirmed_at if accepted else ""
            public_assets.append(asset_view)
        preview_by_id = {asset["id"]: asset["preview_url"] for asset in public_assets}
        readiness = self._preview_export_readiness(result, manifest, public_assets)
        return {
            "assets": public_assets,
            "image_manifest": manifest.as_dict(),
            "main_image": preview_by_id.get(manifest.main_asset_id, ""),
            "carousel_images": [
                preview_by_id[asset_id]
                for asset_id in manifest.carousel_asset_ids
                if asset_id in preview_by_id
            ],
            "detail_images": [
                preview_by_id[asset_id]
                for asset_id in manifest.detail_asset_ids
                if asset_id in preview_by_id
            ],
            **readiness,
        }

    def save_preview(
        self,
        task_id: int,
        items: Sequence[Mapping[str, Any]],
        *,
        workspace_id: str,
    ) -> list[dict[str, Any]]:
        self._require_ready_source_media(task_id, items, workspace_id)
        snapshots = self.repository.save_preview_manifests(
            task_id,
            items,
            workspace_id=workspace_id,
        )
        return [
            {
                "product_draft_id": entry["product_draft_id"],
                "overrides": entry["overrides"],
                "preview_revision": entry["preview_revision"],
                # 保存时被剔除的跨任务/草稿引用（正常为空列表），前端据此提示用户重选这几张图。
                "dropped_asset_ids": list(entry.get("dropped_asset_ids") or []),
            }
            for entry in snapshots
        ]

    def _require_ready_source_media(
        self,
        task_id: int,
        items: Sequence[Mapping[str, Any]],
        workspace_id: str,
    ) -> None:
        """Prevent pending source proxies from entering the library or export manifest."""
        if self.media_assets is None:
            return
        for item in items:
            draft_id = int(item.get("product_draft_id") or 0)
            overrides = item.get("overrides") or {}
            if not draft_id or not isinstance(overrides, Mapping) or MANIFEST_KEY not in overrides:
                continue
            manifest = PreviewImageManifest.from_value(overrides.get(MANIFEST_KEY))
            referenced = tuple(dict.fromkeys((*manifest.live_asset_ids(), *manifest.library_asset_ids)))
            for asset in self.repository.get_assets(
                referenced,
                workspace_id,
                task_id=task_id,
                product_draft_id=draft_id,
            ):
                if not asset.get("source_kind"):
                    continue
                media = self.media_assets.get_asset(
                    str(asset.get("media_asset_id") or ""), workspace_id
                )
                if media is None or str(media.get("status") or "") != "ready":
                    raise PreviewSourceNotReady("处理前图片尚未同步完成，暂不能加入素材库或用于导出")

    def begin_finalize(
        self,
        task_id: int,
        items: Sequence[Mapping[str, Any]],
        *,
        workspace_id: str,
        idempotency_key: str = "",
        launch: bool = True,
        export_format: str = "dxm",
    ) -> dict[str, Any]:
        self._require_ready_source_media(task_id, items, workspace_id)
        run = self.repository.create_finalize_run(
            workspace_id=workspace_id,
            task_id=task_id,
            items=items,
            idempotency_key=idempotency_key,
            workbook_format=export_format,
        )
        if launch and run["status"] in {"queued", "publish_failed"}:
            self._launch(run["id"], workspace_id)
        return self._public_run(run)

    def get_finalize(self, run_id: str, *, workspace_id: str) -> dict[str, Any]:
        run = self.repository.get_finalize_run(run_id, workspace_id)
        if run is None:
            raise LookupError("preview finalization run not found")
        return self._public_run(run)

    def list_finalize_runs(
        self, task_id: int, *, workspace_id: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        """该任务的历史导出记录（按时间倒序），供用户找回已下载的表格。"""
        return [
            self._public_run(run)
            for run in self.repository.list_finalize_runs(
                task_id, workspace_id=workspace_id, limit=limit
            )
        ]

    def retry_finalize(
        self,
        run_id: str,
        *,
        workspace_id: str,
        launch: bool = True,
    ) -> dict[str, Any]:
        run = self.repository.queue_finalize_retry(run_id, workspace_id)
        if launch and run["status"] == "queued":
            self._launch(run_id, workspace_id)
        return self._public_run(run)

    def _launch(self, run_id: str, workspace_id: str) -> bool:
        key = (str(workspace_id), str(run_id))

        def execute() -> None:
            try:
                self.run_finalize(run_id, workspace_id=workspace_id)
            except PreviewPublicationConflict:
                # A retry/recovery worker may have acquired the lease first.
                # The durable run record is authoritative; this worker exits
                # quietly instead of leaking an unhandled daemon exception.
                pass
            finally:
                with self._finalize_worker_lock:
                    self._finalize_workers.pop(key, None)

        with self._finalize_worker_lock:
            current = self._finalize_workers.get(key)
            if current is not None and current.is_alive():
                return False
            thread = threading.Thread(
                target=execute,
                name=f"pp-preview-finalize-{run_id}",
                daemon=True,
            )
            self._finalize_workers[key] = thread
            thread.start()
        return True

    def recover_background_work(self) -> dict[str, int]:
        with self._finalize_worker_lock:
            if any(worker.is_alive() for worker in self._finalize_workers.values()):
                return {"queued": 0, "launched": 0}
        # 跨进程互斥：同一 SQLite 可能被多个运行实例共用，只有拿到文件锁的实例
        # 才执行 recover，避免多个实例同时把仍在真实运行的任务 reset 回 queued
        # 造成 claim 抢占。拿不到锁（其它实例在恢复）则直接跳过。
        with _instance_recover_lock(default_storage_root()) as acquired:
            if not acquired:
                return {"queued": 0, "launched": 0}
            queued = self.repository.recover_interrupted_finalize_runs()
            launched = sum(
                self._launch(str(run["id"]), str(run["workspace_id"]))
                for run in queued
            )
        return {"queued": len(queued), "launched": launched}

    def run_finalize(self, run_id: str, *, workspace_id: str) -> dict[str, Any]:
        claimed = self.repository.claim_finalize_run(run_id, workspace_id)
        if claimed.get("status") in {"completed", "stale"}:
            return self._public_run(claimed)
        token = str(claimed.pop("claim_token", ""))
        stop = threading.Event()
        # 当心跳检测到 claim token 已被其它实例/恢复流程改写时置位，用于让主线程
        # 在发布循环与收尾的各检查点主动终止，避免「无限续约失败 + 主线程静默卡死」。
        claim_lost = threading.Event()
        candidate_workbook: Path | None = None
        started_at = time.monotonic()
        # 看门狗总预算：从任务开始到进入终态（completed / publish_failed / stale）。
        deadline = started_at + self.finalize_deadline_seconds
        timeout_heartbeat = False
        logger.info(
            "preview finalize run=%s: claimed task_id=%s status=%s (budget %ds / export %ds)",
            run_id,
            claimed.get("task_id"),
            claimed.get("status"),
            self.finalize_deadline_seconds,
            self.finalize_export_timeout_seconds,
        )

        def heartbeat() -> None:
            nonlocal timeout_heartbeat
            while not stop.wait(30):
                try:
                    if time.monotonic() > deadline:
                        # 超过当前阶段（发布 / 发布后收尾）的时长上限仍未终态：
                        # 说明主线程被卡住（收尾挂起 / DB 锁 / 被吞掉的异常）。
                        # 主动置 publish_failed，避免前端无限轮询“发布中 100%”。
                        logger.warning(
                            "preview finalize run=%s worker wedged past deadline (%.1fs), forcing publish_failed",
                            run_id,
                            time.monotonic() - started_at,
                        )
                        try:
                            self.repository.mark_finalize_failed(
                                run_id,
                                workspace_id,
                                token,
                                [{
                                    "code": "preview_finalize_timeout",
                                    "message": "preview finalization exceeded the time budget and was marked as failed",
                                }],
                            )
                            timeout_heartbeat = True
                        except Exception as exc:
                            logger.exception(
                                "preview finalize run=%s watchdog could not mark publish_failed: %s",
                                run_id,
                                exc,
                            )
                        return
                    try:
                        self.repository.renew_finalize_claim(run_id, workspace_id, token)
                    except PreviewPublicationConflict:
                        # 租约已被其它实例（或同一 DB 的 recovery 流程）重新 claim，
                        # 本 worker 的 token 已失效。置位 claim_lost 让主线程在各检查点
                        # 主动终止并清理，而不是继续无限续约失败、主线程静默卡死。
                        logger.warning(
                            "preview finalize run=%s claim token lost (claim changed); signalling worker to stop",
                            run_id,
                        )
                        claim_lost.set()
                        return
                except Exception as exc:
                    # renew 失败可能是瞬时 DB 锁 / 网络抖动，不退出线程，
                    # 继续循环，保证 deadline 到点后仍能由心跳把任务置为 fail。
                    logger.warning(
                        "preview finalize run=%s heartbeat renew failed; will keep watching: %s",
                        run_id,
                        exc,
                    )

        pulse = threading.Thread(target=heartbeat, name=f"pp-preview-heartbeat-{run_id}", daemon=True)
        pulse.start()
        try:
            snapshot = list(claimed.get("snapshot") or [])
            # 逐个 SKU 换图引用的预览资产不在 manifest.live_asset_ids 里，
            # 必须一并纳入物化/发布，否则导出时解析不到公网地址、只能回退原图。
            asset_ids = list(
                dict.fromkeys(
                    [
                        str(asset_id)
                        for entry in snapshot
                        for asset_id in entry.get("live_asset_ids") or []
                        if str(asset_id or "").strip()
                    ]
                    + [
                        asset_id
                        for entry in snapshot
                        for asset_id in self._variant_override_asset_ids(entry.get("overrides"))
                    ]
                )
            )
            assets = self.repository.get_assets(asset_ids, workspace_id, task_id=int(claimed["task_id"]))
            if {asset["id"] for asset in assets} != set(asset_ids):
                raise ValueError("finalization snapshot contains a missing image asset")
            materialized = [self._materialize(asset, workspace_id) for asset in assets]
            by_hash: dict[str, dict[str, Any]] = {}
            affected_by_hash: dict[str, list[dict[str, Any]]] = {}
            for asset in materialized:
                digest = str(asset.get("content_hash") or "")
                if not digest:
                    raise ValueError("finalization image has no content hash")
                by_hash.setdefault(digest, asset)
                affected_by_hash.setdefault(digest, []).append({
                    "asset_id": asset["id"],
                    "product_draft_id": asset["product_draft_id"],
                })

            logger.info(
                "preview finalize run=%s: publishing %d unique image hash(es) for task_id=%s",
                run_id,
                len(by_hash),
                claimed["task_id"],
            )
            errors: list[dict[str, Any]] = []
            published: dict[str, str] = {}
            pool = ThreadPoolExecutor(max_workers=min(self.max_publish_workers, max(1, len(by_hash))))
            aborted = False
            try:
                futures = {
                    pool.submit(self._publish_hash, digest, asset, workspace_id): digest
                    for digest, asset in by_hash.items()
                }
                pending = set(futures)
                # 用带超时的 wait 轮询代替无界 as_completed：发布阶段某张图卡住
                # （DNS/网络/COS 抖动）时仍能周期性检查 claim_lost，一旦 token 被
                # 其它实例/恢复流程改写，就主动终止本 worker，而不会无限阻塞。
                while pending:
                    if claim_lost.is_set():
                        aborted = True
                        break
                    done, pending = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
                    if not done:
                        continue
                    for future in done:
                        digest = futures[future]
                        try:
                            published[digest] = future.result()
                        except Exception as exc:
                            failed_asset = by_hash.get(digest) or {}
                            errors.append(
                                {
                                    "content_hash": digest,
                                    "asset_id": by_hash[digest]["id"],
                                    "product_draft_id": by_hash[digest]["product_draft_id"],
                                    "affected_assets": affected_by_hash[digest],
                                    "code": "preview_publish_failed",
                                    "message": self._bounded_error(exc),
                                }
                            )
                        try:
                            self.repository.update_finalize_progress(
                                run_id,
                                workspace_id,
                                token,
                                published_count=len(published),
                                failed_count=len(errors),
                                errors=errors,
                            )
                        except PreviewPublicationConflict:
                            # token 已被改写：进度写入失败，立即终止不再续约。
                            aborted = True
                            break
                    if aborted:
                        break
            finally:
                if aborted:
                    # 主动终止时不要 join，否则会被卡住的 hash 阻塞而无法退出。
                    try:
                        pool.shutdown(wait=False, cancel_futures=True)
                    except TypeError:  # Python < 3.9 无 cancel_futures
                        pool.shutdown(wait=False)
                else:
                    pool.shutdown(wait=True)
            if aborted:
                logger.warning(
                    "preview finalize run=%s claim lost during publish; worker aborting",
                    run_id,
                )
                return self._public_run(
                    self.repository.get_finalize_run(run_id, workspace_id) or {}
                )
            logger.info(
                "preview finalize run=%s: published %d/%d images in %.1fs (errors=%d)",
                run_id,
                len(published),
                len(by_hash),
                time.monotonic() - started_at,
                len(errors),
            )
            if errors:
                return self._public_run(
                    self.repository.mark_finalize_failed(run_id, workspace_id, token, errors)
                )

            # 发布完成，进入「导出→生成表格→写终态」阶段：收紧看门狗预算，
            # 避免发布都成功后收尾仍长期卡住、前端停在“发布中 100%”。
            deadline = time.monotonic() + self.finalize_export_timeout_seconds

            # 收尾阶段 token 校验：发布虽已完成，但心跳可能刚发现 token 已被其它
            # 实例/恢复流程改写。此时不应写终态（新 owner 会接管），主动退出。
            if claim_lost.is_set():
                logger.warning(
                    "preview finalize run=%s claim lost entering export phase; worker aborting",
                    run_id,
                )
                return self._public_run(
                    self.repository.get_finalize_run(run_id, workspace_id) or {}
                )

            if not self._snapshot_current(
                int(claimed["task_id"]), snapshot, workspace_id
            ):
                return self._public_run(
                    self.repository.mark_finalize_stale(run_id, workspace_id, token)
                )
            asset_urls = {
                asset["id"]: published[str(asset["content_hash"])]
                for asset in materialized
            }
            rows = self._export_rows(int(claimed["task_id"]), snapshot, asset_urls, workspace_id)
            if len(rows) != len(snapshot):
                raise ValueError("finalization export rows do not match its snapshot")
            # _export_rows 只返回全部商品都合格时的行，顺序与 snapshot 一一对应；
            # 这里按商品归因工作簿阶段（如轮播图数量不足）的失败。
            row_draft_ids = [
                int(entry.get("product_draft_id") or 0) for entry in snapshot
            ]
            exports: list[list[Any]] = []
            export_errors: list[dict[str, Any]] = []
            for row, draft_id in zip(rows, row_draft_ids):
                try:
                    exports.extend(_dxm_export_rows(row))
                except ValueError as exc:
                    export_errors.append(
                        {
                            "code": "preview_export_invalid",
                            "message": self._bounded_error(exc),
                            "product_draft_id": draft_id,
                        }
                    )
            if export_errors:
                raise PreviewExportInvalid(export_errors)
            snapshot = [
                {**entry, "_export_row_version": 1, "export_row": deepcopy(row)}
                for entry, row in zip(snapshot, rows)
            ]
            if not exports:
                raise ValueError("task has no exportable rows")
            logger.info(
                "preview finalize run=%s: exported %d product row(s) / %d spreadsheet row(s)",
                run_id,
                len(rows),
                len(exports),
            )
            run_root = self.assets.output_root / f"task_{int(claimed['task_id'])}" / "finalizations" / run_id
            run_root.mkdir(parents=True, exist_ok=True)
            temporary = run_root / f".{token}.xlsx.tmp"
            workbook_format = str(claimed.get("workbook_format") or "dxm")
            if workbook_format in {MS_KIND_APPAREL, MS_KIND_GENERAL}:
                final = (
                    run_root
                    / f"miaoshou_{workbook_format}_task_{int(claimed['task_id'])}_{token}.xlsx"
                )
                spreadsheet_rows = create_miaoshou_workbook(rows, workbook_format, temporary)
            else:
                final = run_root / f"dxm_import_task_{int(claimed['task_id'])}_{token}.xlsx"
                # 补齐变种网格属于「替用户改了导出内容」，必须留痕：补齐了哪几组、
                # 其中多少组是预检侧删掉后按 0 库存占位的。
                for row in rows:
                    gaps = variant_grid_gaps(row)
                    if not gaps:
                        continue
                    business_logger("ai_processing").info(
                        "店小秘导出自动补齐变种网格: skc=%s %s×%s 应为 %d 组 / 当前 %d 组 / "
                        "补齐 %d 组（已删除按 0 库存占位 %d 组）示例=%s",
                        str(row.get("skc") or row.get("sku") or "").strip() or "-",
                        gaps["axis1"] or "-",
                        gaps["axis2"] or "-",
                        gaps["expected"],
                        gaps["present"],
                        gaps["missing_count"],
                        gaps["excluded_count"],
                        "、".join(gaps["sample"]) or "-",
                    )
                create_result_workbook(rows, temporary)
                spreadsheet_rows = len(exports)
            logger.info(
                "preview finalize run=%s: workbook staged at %s",
                run_id,
                temporary,
            )
            if not self._snapshot_current(
                int(claimed["task_id"]), snapshot, workspace_id
            ):
                temporary.unlink(missing_ok=True)
                return self._public_run(
                    self.repository.mark_finalize_stale(run_id, workspace_id, token)
                )
            os.replace(temporary, final)
            # 导出成功后登记「上架标题」：核价采集按标题兜底匹配时要用（PP 货号优先）。
            self._record_listed_titles(workspace_id, rows)
            candidate_workbook = final
            completed = self.repository.mark_finalize_completed(
                run_id,
                workspace_id,
                token,
                workbook_path=str(final),
                row_count=int(spreadsheet_rows),
                product_count=len(rows),
                snapshot=snapshot,
            )
            if completed.get("status") != "completed":
                final.unlink(missing_ok=True)
            else:
                candidate_workbook = None
            logger.info(
                "preview finalize run=%s: reached terminal status=%s (%d products / %d rows) in %.1fs",
                run_id,
                completed.get("status"),
                len(rows),
                len(exports),
                time.monotonic() - started_at,
            )
            return self._public_run(completed)
        except PreviewPublicationConflict:
            if candidate_workbook is not None:
                candidate_workbook.unlink(missing_ok=True)
            raise
        except Exception as exc:
            if candidate_workbook is not None:
                candidate_workbook.unlink(missing_ok=True)
            if isinstance(exc, PreviewExportInvalid):
                # 导出阶段逐商品归因的失败：保留每条的 product_draft_id，
                # 前端据此定位失败链接并一键剔除。
                errors = exc.errors
            else:
                errors = [
                    {
                        "code": "preview_finalize_failed",
                        "message": self._bounded_error(exc),
                        # 兜底失败也要带归属：导出阶段的异常（工作簿生成、写盘等）
                        # 只影响单个商品时，前端才能「只看失败链接」并一键剔除。
                        "product_draft_id": self._infer_failed_draft_id(exc, snapshot),
                    }
                ]
            logger.exception(
                "preview finalize run=%s: failed after %.1fs: %s",
                run_id,
                time.monotonic() - started_at,
                exc,
            )
            try:
                failed = self.repository.mark_finalize_failed(
                    run_id,
                    workspace_id,
                    token,
                    errors,
                )
                return self._public_run(failed)
            except PreviewPublicationConflict:
                raise
        finally:
            stop.set()
            pulse.join(timeout=1)

    def finalize_download_path(self, run_id: str, task_id: int, *, workspace_id: str) -> Path:
        run = self.repository.get_finalize_run(run_id, workspace_id)
        if run is None or int(run.get("task_id") or 0) != int(task_id):
            raise LookupError("preview finalization run not found")
        if run.get("status") != "completed" or not run.get("workbook_path"):
            raise FileNotFoundError("preview finalization workbook is not ready")
        return self.assets.require_managed_file(str(run["workbook_path"]))

    def _miaoshou_destination(
        self, run: Mapping[str, Any], task_id: int, kind: str
    ) -> Path:
        workbook_path = str(run.get("workbook_path") or "")
        if not workbook_path:
            raise FileNotFoundError("preview finalization workbook is not ready")
        run_root = Path(workbook_path).resolve().parent
        return run_root / f"miaoshou_{kind}_task_{int(task_id)}.xlsx"

    def miaoshou_download_path(
        self, task_id: int, run_id: str, kind: str, *, workspace_id: str
    ) -> Path:
        """妙手导出文件的下载路径；文件不存在（尚未生成）时抛错由接口转 404。"""
        if kind not in {MS_KIND_APPAREL, MS_KIND_GENERAL}:
            raise ValueError("miaoshou export kind must be apparel or general")
        run = self.repository.get_finalize_run(run_id, workspace_id)
        if run is None or int(run.get("task_id") or 0) != int(task_id):
            raise LookupError("preview finalization run not found")
        path = self._miaoshou_destination(run, task_id, kind)
        if run.get("status") != "completed":
            raise FileNotFoundError("preview finalization has not completed")
        if not path.is_file():
            if str(run.get("workbook_format") or "dxm") == kind:
                return self.finalize_download_path(run_id, task_id, workspace_id=workspace_id)
            raise FileNotFoundError("miaoshou workbook has not been generated")
        return self.assets.require_managed_file(str(path))

    def export_miaoshou_workbook(
        self,
        task_id: int,
        run_id: str,
        kind: str,
        *,
        workspace_id: str = "local",
    ) -> dict[str, Any]:
        """只消费本次历史导出冻结的业务行，不再查询或发布当前素材。"""
        if kind not in {MS_KIND_APPAREL, MS_KIND_GENERAL}:
            raise ValueError("miaoshou export kind must be apparel or general")
        run = self.repository.get_finalize_run(run_id, workspace_id)
        if run is None or int(run.get("task_id") or 0) != int(task_id):
            raise LookupError("preview finalization run not found")
        if run.get("status") != "completed":
            raise FileNotFoundError("preview finalization has not completed")
        destination = self._miaoshou_destination(run, task_id, kind)
        snapshot = list(run.get("snapshot") or [])
        complete = (
            bool(snapshot)
            and len(snapshot) == int(run.get("product_count") or 0)
            and all(frozen_export_row_is_valid(entry) for entry in snapshot)
            and snapshot_hash([
                {key: value for key, value in entry.items()
                 if key not in {"_export_row_version", "export_row"}}
                for entry in snapshot
            ]) == str(run.get("snapshot_hash") or "")
        )
        if not complete:
            if destination.is_file():
                self.assets.require_managed_file(str(destination))
                return self._miaoshou_export_result(
                    task_id, run_id, kind, destination, run.get("row_count") or 0,
                    run.get("product_count") or 0,
                )
            if str(run.get("workbook_format") or "dxm") == kind:
                original = self.finalize_download_path(run_id, task_id, workspace_id=workspace_id)
                return self._miaoshou_export_result(
                    task_id, run_id, kind, original, run.get("row_count") or 0,
                    run.get("product_count") or 0,
                )
            raise ValueError("该历史未保存完整业务快照，无法转换新模板；请重新预检创建新导出")
        rows = [deepcopy(dict(entry["export_row"])) for entry in snapshot]
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=f".{destination.stem}.", suffix=".xlsx", delete=False
        ) as staging:
            temporary = Path(staging.name)
        try:
            spreadsheet_rows = create_miaoshou_workbook(rows, kind, temporary)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return self._miaoshou_export_result(
            task_id, run_id, kind, destination, spreadsheet_rows, len(rows)
        )

    @staticmethod
    def _miaoshou_export_result(
        task_id: int, run_id: str, kind: str, destination: Path,
        spreadsheet_rows: int, product_count: int,
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "run_id": run_id,
            "kind": kind,
            "file": destination.name,
            "row_count": int(spreadsheet_rows),
            "product_count": int(product_count),
            "download": (
                f"/api/product-processing/tasks/{task_id}/preview/finalize/"
                f"{run_id}/miaoshou-download?kind={kind}"
            ),
        }

    def preview_asset_content(
        self,
        asset_id: str,
        *,
        workspace_id: str,
        expires: int,
        signature: str,
    ) -> tuple[Path, str]:
        asset = self.repository.get_asset(asset_id, workspace_id)
        if asset is None or not asset.get("managed_path"):
            raise LookupError("preview image asset not found")
        now = int(time.time())
        if int(expires) < now or int(expires) > now + 3 * 3600:
            raise LookupError("preview image asset link expired")
        expected = self._asset_access_signature(asset, int(expires))
        if not hmac.compare_digest(expected, str(signature or "")):
            raise LookupError("preview image asset not found")
        path = self.assets.require_workspace_preview_asset(
            str(asset["managed_path"]),
            workspace_id=workspace_id,
        )
        return path, str(asset.get("content_type") or "image/jpeg")

    def preview_asset_file(self, asset_id: str, *, workspace_id: str) -> tuple[Path, str]:
        """登录态直读预览原图（不校验签名）。

        签名地址只活 ~2 小时，草稿库/发布页表单存下的地址过期后再读必然 404 ——
        文件明明还在。和 ``media_asset_content`` 的第 2 条路同款：已登录（Bearer）
        就放行，前端 httpBlob 剥掉过期签名后走这条。
        """
        asset = self.repository.get_asset(asset_id, workspace_id)
        if asset is None or not asset.get("managed_path"):
            raise LookupError("preview image asset not found")
        path = self.assets.require_workspace_preview_asset(
            str(asset["managed_path"]),
            workspace_id=workspace_id,
        )
        return path, str(asset.get("content_type") or "image/jpeg")

    def _materialize(self, asset: dict[str, Any], workspace_id: str) -> dict[str, Any]:
        media_asset_id = str(asset.get("media_asset_id") or "")
        if media_asset_id and self.media_assets is not None:
            path, content_type = self.media_assets.require_ready_managed_file(
                media_asset_id, workspace_id=workspace_id
            )
            content = path.read_bytes()
            return {
                **asset,
                "content_hash": hashlib.sha256(content).hexdigest(),
                "content_type": content_type,
                "byte_size": len(content),
            }
        managed = str(asset.get("managed_path") or "")
        if managed and asset.get("content_hash"):
            path = self.assets.require_workspace_preview_asset(managed, workspace_id=workspace_id)
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != str(asset["content_hash"]):
                raise ValueError("managed preview asset hash mismatch")
            return asset
        if managed:
            # Compatibility for a former canvas acceptance path which stored this
            # API display URL in ``managed_path``.  Resolve only an asset from the
            # same task/draft/workspace; a browser URL never becomes a storage
            # authority.  Keeps finalization able to publish these proxy assets.
            referenced_id = self._preview_asset_id(managed)
            referenced = (
                self.repository.get_asset(referenced_id, workspace_id)
                if referenced_id
                else None
            )
            if (
                referenced is not None
                and str(referenced.get("id") or "") != str(asset.get("id") or "")
                and int(referenced.get("task_id") or 0) == int(asset.get("task_id") or 0)
                and int(referenced.get("product_draft_id") or 0)
                == int(asset.get("product_draft_id") or 0)
            ):
                materialized = self._materialize(referenced, workspace_id)
                return {
                    **materialized,
                    "id": str(asset.get("id") or materialized.get("id") or ""),
                }
        source_url = str(asset.get("source_url") or "")
        if not source_url or not is_safe_external_url(source_url):
            raise ValueError("preview asset source is unavailable")
        if self._trusted(source_url):
            # Reusing a trusted configured COS URL needs no download or PUT.
            url_identity = hashlib.sha256(f"trusted-url:{source_url}".encode("utf-8")).hexdigest()
            return self.repository.mark_asset_reused_public_url(
                asset["id"],
                workspace_id,
                source_url,
                content_hash=url_identity,
            )
        claim = self.repository.claim_materialization(asset["id"], workspace_id)
        claim_token = str(claim.pop("materialize_claim_token", ""))
        if not claim_token:
            return claim
        try:
            fetched = self.public_image_fetcher(source_url)
            decoded = validate_preview_image(bytes(fetched.content), str(fetched.media_type or ""))
            path = self.assets.save_preview_asset(
                decoded.content,
                decoded.content_hash,
                decoded.suffix,
                workspace_id=workspace_id,
            )
            return self.repository.mark_materialization_succeeded(
                asset["id"],
                workspace_id,
                claim_token,
                managed_path=str(path),
                content_hash=decoded.content_hash,
                content_type=decoded.content_type,
                byte_size=len(decoded.content),
                width=decoded.width,
                height=decoded.height,
            )
        except Exception as exc:
            self.repository.mark_materialization_failed(
                asset["id"],
                workspace_id,
                claim_token,
                "preview_materialization_failed",
                self._bounded_error(exc),
            )
            raise

    def _publish_hash(self, digest: str, asset: dict[str, Any], workspace_id: str) -> str:
        existing = self.repository.get_publication(workspace_id, digest)
        if existing and existing.get("status") == "published":
            if self._trusted(existing.get("public_url")):
                return str(existing["public_url"])
            self.repository.invalidate_publication(
                workspace_id,
                digest,
                str(existing.get("public_url") or ""),
            )
        if asset.get("availability") == "published" and self._trusted(asset.get("public_url") or asset.get("source_url")):
            return str(asset.get("public_url") or asset.get("source_url"))
        if self.publisher is None:
            raise ValueError("COS publisher is not configured")
        try:
            claim = self.repository.claim_publication(
                workspace_id,
                digest,
                content_type=str(asset.get("content_type") or "image/jpeg"),
                byte_size=int(asset.get("byte_size") or 0),
            )
        except PreviewPublicationConflict:
            for delay in (0.25, 0.5, 1.0, 2.0, 2.0):
                time.sleep(delay)
                current = self.repository.get_publication(workspace_id, digest)
                if current and current.get("status") == "published" and self._trusted(current.get("public_url")):
                    return str(current["public_url"])
                if current and current.get("status") == "publish_failed":
                    break
            claim = self.repository.claim_publication(
                workspace_id,
                digest,
                content_type=str(asset.get("content_type") or "image/jpeg"),
                byte_size=int(asset.get("byte_size") or 0),
            )
        if claim.get("status") == "published":
            url = str(claim.get("public_url") or "")
            if self._trusted(url):
                return url
            raise ValueError("persisted COS object is no longer publicly readable")
        token = str(claim.pop("claim_token", ""))
        try:
            media_asset_id = str(asset.get("media_asset_id") or "")
            if media_asset_id and self.media_assets is not None:
                path, _content_type = self.media_assets.require_ready_managed_file(
                    media_asset_id, workspace_id=workspace_id
                )
            else:
                path = self.assets.require_workspace_preview_asset(
                    str(asset.get("managed_path") or ""),
                    workspace_id=workspace_id,
                )
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError("preview publication bytes do not match content hash")
            suffix = {"image/png": ".png", "image/webp": ".webp", "image/avif": ".avif"}.get(
                str(asset.get("content_type") or "").casefold(),
                ".jpg",
            )
            url = self._publish_with_retry(
                content,
                str(asset.get("content_type") or "image/jpeg"),
                suffix,
                digest,
                workspace_id,
            )
            if not self._trusted(url):
                raise ValueError("COS returned an untrusted or non-public image URL")
            self.repository.mark_publication_succeeded(workspace_id, digest, token, url)
            return url
        except Exception as exc:
            self.repository.mark_publication_failed(
                workspace_id,
                digest,
                token,
                "preview_publish_failed",
                self._bounded_error(exc),
            )
            raise

    def ensure_public_urls(
        self, values: Sequence[Any], workspace_id: str
    ) -> dict[str, str]:
        """把最终保留图片发布到图床，返回「原地址 → 公网地址」映射。

        严格口径：映射值为空串表示该图没有通过图床（资产已删、上传失败等），
        调用方据此把商品标记为发布失败、不允许进入产品库展示。
        已发布过的资产直接复用 ``public_url``；多张图并发发布，单张失败不影响其他张。
        已经是可信公网地址的（如采集原图兜底）原样返回。
        """
        mapping: dict[str, str] = {}
        pending: list[tuple[str, dict[str, Any]]] = []
        for raw in values or []:
            value = str(raw or "").strip()
            if not value or value in mapping:
                continue
            mapping[value] = ""
            lowered = value.lower()
            if lowered.startswith(("http://", "https://")):
                if self._trusted(value) or (lowered.startswith("https://") and is_safe_external_url(value)):
                    mapping[value] = value
                continue
            asset_id = self._preview_asset_id(value)
            if not asset_id:
                continue
            asset = self.repository.get_asset(asset_id, workspace_id)
            if asset is None:
                continue
            existing = self._safe_public_value(asset.get("public_url"))
            if existing and self._trusted(existing):
                mapping[value] = existing
                continue
            pending.append((value, asset))
        if not pending:
            return mapping

        def _publish_one(value: str, asset: dict[str, Any]) -> str:
            materialized = self._materialize(asset, workspace_id)
            digest = str(materialized.get("content_hash") or "")
            if not digest:
                raise ValueError("image asset has no content hash")
            url = self._safe_public_value(
                self._publish_hash(digest, materialized, workspace_id)
            )
            if not url:
                raise ValueError("publisher returned an empty URL")
            self.repository.mark_asset_reused_public_url(
                str(asset.get("id") or ""), workspace_id, url, content_hash=digest
            )
            return url

        with ThreadPoolExecutor(
            max_workers=min(self.max_publish_workers, len(pending))
        ) as pool:
            futures = {
                pool.submit(_publish_one, value, asset): value
                for value, asset in pending
            }
            for future, value in futures.items():
                try:
                    mapping[value] = future.result()
                except Exception:  # noqa: BLE001 - 单张失败只影响该图，由调用方判失败
                    logger.warning(
                        "final image publish failed value=%s", value[:80], exc_info=True
                    )
        return mapping

    def _publish_with_retry(
        self,
        content: bytes,
        content_type: str,
        suffix: str,
        digest: str,
        workspace_id: str,
    ) -> str:
        # 网络抖动 / 节点更换 / COS 偶发失败时自动重连重试：区分瞬时网络错误与业务错误，
        # 瞬时错误最多重试 _PUBLISH_TRANSIENT_MAX_ATTEMPTS 次，业务错误快速失败减少无谓等待。
        base_delay = _PUBLISH_RETRY_BASE_DELAY
        last_exc: Exception | None = None
        for attempt in range(1, _PUBLISH_TRANSIENT_MAX_ATTEMPTS + 1):
            try:
                url = str(self.publisher(content, content_type, suffix, digest, workspace_id) or "")
                if not url:
                    raise ValueError("COS publisher returned an empty URL")
                if not self._trusted(url):
                    # CDN 传播中或节点切换后对象尚未公开可读：视为瞬时问题，换新 URL 重试。
                    raise _PublishUntrustedUrlError("COS returned an untrusted or non-public image URL")
                return url
            except Exception as exc:
                last_exc = exc
                transient = self._is_transient_publish_error(exc)
                limit = _PUBLISH_TRANSIENT_MAX_ATTEMPTS if transient else _PUBLISH_FAST_MAX_ATTEMPTS
                logger.warning(
                    "finalize publish retry digest=%s content_type=%s transient=%s attempt=%d/%d failed: %s",
                    digest[:16],
                    content_type,
                    transient,
                    attempt,
                    limit,
                    self._bounded_error(exc),
                )
                if attempt >= limit:
                    break
                time.sleep(min(base_delay * (2 ** (attempt - 1)), _PUBLISH_RETRY_MAX_DELAY))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _is_transient_publish_error(exc: Exception) -> bool:
        if isinstance(exc, (_PublishUntrustedUrlError, OSError, TimeoutError)):
            return True
        message = str(exc).casefold()
        return any(token in message for token in _PUBLISH_TRANSIENT_TOKENS)

    @staticmethod
    def _variant_override_asset_ids(overrides: Mapping[str, Any] | None) -> list[str]:
        """预检侧逐个 SKU 换图时引用的预览资产 ID（http(s) 直链无需发布）。"""
        if not isinstance(overrides, Mapping):
            return []
        raw = overrides.get("variant_image_overrides") or {}
        if not isinstance(raw, Mapping):
            return []
        ids: list[str] = []
        for value in raw.values():
            text = str(value or "").strip()
            if text and not text.lower().startswith(("http://", "https://")):
                ids.append(text)
        return ids

    @staticmethod
    def _resolve_variant_image_urls(
        raw: Any, asset_urls: Mapping[str, str]
    ) -> dict[str, str]:
        """把逐个 SKU 换图的原始值解析成公网地址（资产 ID → 发布后的地址）。"""
        if not isinstance(raw, Mapping):
            return {}
        resolved: dict[str, str] = {}
        for key, value in raw.items():
            variant_key = str(key or "").strip()
            text = str(value or "").strip()
            if not variant_key or not text:
                continue
            if text.lower().startswith(("http://", "https://")):
                resolved[variant_key] = text
                continue
            url = str(asset_urls.get(text) or "").strip()
            if url:
                resolved[variant_key] = url
        return resolved

    def _infer_failed_draft_id(
        self, exc: BaseException, snapshot: Sequence[Mapping[str, Any]]
    ) -> int | None:
        """从异常里推断失败商品。

        工作簿阶段的部分异常（如 ``KeyError('12')``、消息里带草稿 id）只归咎某一个
        商品；能对上快照里的草稿就返回该 id，否则返回 None（整批失败，无法定位）。
        """
        candidate = getattr(exc, "product_draft_id", None)
        tokens = [candidate]
        for arg in exc.args:
            tokens.append(arg)
        draft_ids = {
            int(entry.get("product_draft_id") or 0)
            for entry in snapshot
            if entry.get("product_draft_id") is not None
        }
        for token in tokens:
            try:
                value = int(str(token).strip())
            except (TypeError, ValueError):
                continue
            if value in draft_ids:
                return value
        return None

    def _export_rows(
        self,
        task_id: int,
        snapshot: list[dict[str, Any]],
        asset_urls: Mapping[str, str],
        workspace_id: str,
    ) -> list[dict[str, Any]]:
        task = self.product_repository.get_task(task_id, workspace_id)
        if task is None:
            raise LookupError("product processing task not found")
        by_draft = {
            int(item["product_draft_id"]): item
            for item in task.get("items") or []
            if item.get("product_draft_id") is not None
        }
        # 一次性批量加载导出所需草稿，避免逐条 get_draft 的 N+1 串行查询
        # 在并发任务下被 SQLite 锁拖慢数分钟（发布成功却卡在收尾的主因之一）。
        draft_ids = [int(entry.get("product_draft_id") or 0) for entry in snapshot]
        drafts_by_id = {
            int(draft["id"]): draft
            for draft in self.product_repository.get_drafts(
                draft_ids, workspace_id=workspace_id
            )
        }
        rows: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for entry in snapshot:
            draft_id = int(entry["product_draft_id"])
            try:
                rows.append(
                    self._export_row(
                        draft_id, entry, by_draft, drafts_by_id, asset_urls, workspace_id,
                        task_settings=task.get("settings"),
                    )
                )
            except ValueError as exc:
                # 逐商品归因：单个商品不满足导出条件时保留 product_draft_id，
                # 收集完再整体抛错，前端才能「只看失败链接」并一键剔除。
                errors.append(
                    {
                        "code": "preview_export_invalid",
                        "message": self._bounded_error(exc),
                        "product_draft_id": draft_id,
                    }
                )
        if errors:
            raise PreviewExportInvalid(errors)
        # 规格图 AI 重绘：只救「检测不通过」的 SKU（判定干净的原图不动），失败保留避让裁剪。
        # 重绘是增益能力，任何异常都不能把用户已经跑完的导出搞挂。
        try:
            self.apply_sku_redraw_rows(
                rows,
                [int(entry.get("product_draft_id") or 0) for entry in snapshot],
                drafts_by_id,
                workspace_id,
                task_id=task_id,
            )
        except Exception:  # noqa: BLE001 - 重绘失败按未重绘处理，导出继续
            logger.warning("sku redraw export pass skipped", exc_info=True)
        return rows

    def _export_row(
        self,
        draft_id: int,
        entry: Mapping[str, Any],
        by_draft: Mapping[int, Mapping[str, Any]],
        drafts_by_id: Mapping[int, Mapping[str, Any]],
        asset_urls: Mapping[str, str],
        workspace_id: str,
        *,
        task_settings: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = by_draft.get(draft_id) or {}
        result = dict(item.get("result") or {})
        if sku_availability.is_featured_processing(result, task_settings):
            result["featured_sku"] = True
        # 服务端兜底：失败/待确认链接即使被客户端误提交，也绝不允许进入最终表格。
        status = str(item.get("status") or result.get("status") or "")
        media_integrity = result.get("media_integrity")
        if (
            status in {"failed", "attention_required"}
            or bool(result.get("partial_result"))
            or (
                isinstance(media_integrity, Mapping)
                and media_integrity.get("ok") is False
            )
        ) and not marketing_partial_exportable(result):
            title = str(result.get("optimized_title") or "").strip()
            # 同样按失败归因选话术：生图回退来源图不该说成上游识别不到。
            grid_status = str(
                ((result.get("provider_status_classes") or {}).get("four_grid") or "")
            )
            hint = (
                AI_GENERATION_FAILED_HINT
                if grid_status == "source_fallback"
                else FAILED_LINK_OPERATOR_HINT
            )
            raise ValueError(f"{title or '商品'}：{hint}")
        manifest = PreviewImageManifest.from_value(entry.get("manifest"))
        main = asset_urls.get(manifest.main_asset_id, "")
        if not main:
            # 未生成/未选择主图时回退来源主图（同强制入库回退来源图），保证可直接导出。
            main = self._source_main_fallback(
                draft_id, result, workspace_id, drafts_by_id
            )
        carousel = [asset_urls.get(asset_id, "") for asset_id in manifest.carousel_asset_ids]
        details = [asset_urls.get(asset_id, "") for asset_id in manifest.detail_asset_ids]
        require_final_public_image_urls([main, *carousel, *details])
        overrides = dict(entry.get("overrides") or {})
        overrides.update(
            {
                "main_image": main,
                "carousel_images": carousel,
                "detail_images": details,
            }
        )
        overrides.pop("image_slot_overrides", None)
        # 逐个 SKU 换图：原始值可能是预览资产 ID，这里统一解析成公网地址，
        # 供工作簿按 variantKey 直接取用（http(s) 直链原样保留）。
        variant_image_urls = self._resolve_variant_image_urls(
            overrides.get("variant_image_overrides"), asset_urls
        )
        if variant_image_urls:
            overrides["variant_image_urls"] = variant_image_urls
        mode = str(overrides.get("variant_image_mode") or "auto").strip().lower()
        draft_for_mode = drafts_by_id.get(draft_id) or {}
        if not overrides.get("variant_image_mode") and isinstance(draft_for_mode, Mapping):
            draft_overrides = draft_for_mode.get("preview_overrides")
            if isinstance(draft_overrides, Mapping) and draft_overrides.get("variant_image_mode"):
                overrides["variant_image_mode"] = str(draft_overrides["variant_image_mode"]).strip().lower()
                mode = str(overrides["variant_image_mode"]).strip().lower()
        # 草稿 SKU 结论随行下发（指纹校验需要当前图集，工作簿是纯函数模块拿不到）：
        # auto 策略的原图可用性 + 含中文 SKU 的兜底剔除键。后者让「SKU 规格图检出中文」
        # 的变种一律不导出，前端没提交（关掉「优化链接 SKU」）、手工清除或老批次数据
        # 也照样过滤。
        featured_auto = sku_availability.keep_featured_auto_source(result, mode)
        sku_state = {} if featured_auto else self._row_sku_availability(draft_id, workspace_id, drafts_by_id)
        # 精选自动不按普通流程的图片检测结论暗删 SKU；用户手工剔除的键仍在 overrides 中。
        if not featured_auto:
            cropable_keys = {
                str(key).strip() for key in (sku_state.get("text_box_variant_keys") or [])
            }
            sku_availability.merge_excluded_variant_keys(
                overrides,
                [
                    key for key in (sku_state.get("chinese_variant_keys") or [])
                    if str(key).strip() not in cropable_keys
                ],
            )
        # 宽松模式兜底：把「非 1:1 / 最小边 < 800」的规格原图物理放大到 800×800，
        # 规避店小秘「变种预览图必须方图且 ≥800，否则整单发布失败」的硬限制。
        # ai 模式全部由重绘成品替代，不能再用规格原图规范化结果去覆盖人工/重绘口径。
        if not featured_auto and mode != "ai":
            self._normalize_sku_source_images(
                records=result.get("source_variant_records") or [],
                overrides=overrides,
                sku_state=sku_state,
                draft=draft_for_mode,
                workspace_id=workspace_id,
                main_image=main,
            )
        result["preview_overrides"] = overrides
        # SKU 规格图来源：老批次结果里可能没有 source_variant_records，
        # 从草稿 raw_payload 回填，保证店小秘/妙手导出能按 SKU 落规格图。
        if "source_variant_records" not in result:
            draft = drafts_by_id.get(draft_id) or {}
            raw_payload = draft.get("raw_payload")
            if isinstance(raw_payload, Mapping):
                variants = raw_payload.get("source_variant_records")
                if not variants and (
                    raw_payload.get("source_variant_records_all")
                    or raw_payload.get("sku_name_deletes")
                ):
                    raise ValueError("没有保留的 SKU，请先恢复规格或重新采集")
                if variants:
                    result["source_variant_records"] = variants
                    if "source_variant_deleted_records" in raw_payload:
                        result["source_variant_deleted_records"] = raw_payload["source_variant_deleted_records"]
        # auto 策略：原图是否可用（口径与 service.mark_row_sku_availability 一致）。
        result["sku_source_usable"] = bool(sku_state.get("usable_source"))
        return result

    def _record_listed_titles(
        self, workspace_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """导出成功后登记商品的上架标题（货源台账做标题兜底匹配用）。

        旁路写入，失败只记日志：台账问题不能影响用户已经完成的导出。
        """
        entries: list[tuple[str, str]] = []
        for row in rows:
            skc = str(row.get("skc") or "").strip()
            overrides = row.get("preview_overrides")
            override_title = (
                overrides.get("title") if isinstance(overrides, Mapping) else ""
            )
            title = str(
                override_title
                or row.get("optimized_title")
                or row.get("title")
                or ""
            ).strip()
            if skc and title:
                entries.append((skc, title))
        if not entries:
            return
        database_path = str(getattr(self.repository.database.engine.url, "database", "") or "")
        if not database_path or database_path == ":memory:":
            return
        try:
            from wh_local.modules.sourcing_ledger.repository import (
                SourcingLedgerRepository,
            )
            from wh_local.modules.sourcing_ledger.service import SourcingLedgerService

            SourcingLedgerService(
                SourcingLedgerRepository(database_path)
            ).record_listed_titles(workspace_id, entries)
        except Exception:  # noqa: BLE001 - 旁路登记，失败不影响导出
            logger.warning("record listed titles failed for workspace %s", workspace_id)

    def sku_availability_state(
        self,
        draft_id: int,
        workspace_id: str = "local",
        *,
        draft: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """草稿规格图可用性结论（供预检页把 auto 档的「未判定」讲清楚）。

        返回 ``resolve_draft_usable`` 的口径：``judged``/``clean``/``usable_source``
        /``reason``。``reason`` 取值：
        - ``never_judged``：从未跑过判断 → auto 会全部回退主图
        - ``scope_relaxed`` / ``skipped`` / ``missing`` / ``pending`` / ``not_decided``
        - ``unavailable``：判定含中文 → auto 回退主图
        - ``clean``：判定干净 → auto 用规格原图
        - ``fingerprint_stale`` / ``media_unavailable``：结论已失效
        """
        if draft is None:
            try:
                draft = self.product_repository.get_draft(
                    draft_id, workspace_id=workspace_id
                ) or {}
            except Exception:  # noqa: BLE001 - 读不到草稿时按未判定
                return {"judged": False, "clean": False, "usable_source": False, "reason": "never_judged"}
        stored = sku_availability.load(draft.get("sku_availability_raw"))
        if not stored:
            return {"judged": False, "clean": False, "usable_source": False, "reason": "never_judged"}
        if bool(stored.get("scope_relaxed")):
            return {"judged": False, "clean": False, "usable_source": False, "reason": "scope_relaxed"}
        status = str(stored.get("status") or "")
        if status not in sku_availability.DECIDED_STATUSES:
            return {
                "judged": False, "clean": False, "usable_source": False,
                "reason": status or "not_decided",
            }
        if self.media_assets is None:
            return {"judged": False, "clean": False, "usable_source": False, "reason": "media_unavailable"}
        try:
            groups = self.media_assets.list_draft_media(workspace_id, int(draft_id))
            views, _relaxed = sku_availability.keep_active_sku_views(
                groups.get("sku", []), draft.get("raw_payload"),
            )
            current = sku_availability.fingerprint_of(
                [
                    view for view in views
                    if str(view.get("status") or "") == "ready" and str(view.get("asset_id") or "")
                ]
            )
        except Exception:  # noqa: BLE001 - 当前图集读不出来时保守按未判定
            return {"judged": False, "clean": False, "usable_source": False, "reason": "media_unavailable"}
        result = sku_availability.resolve_draft_usable(stored, current_fingerprint=current)
        # 老结论里没有 uncropable_variant_keys：用当前图幅尺寸现算，避免要求用户重跑
        # 一次可用性判断才能看到正确预览。
        if result.get("judged"):
            result["uncropable_variant_keys"] = self._uncropable_variant_keys(
                stored, views, draft.get("raw_payload") or {},
            )
        return result

    @staticmethod
    def _uncropable_variant_keys(
        stored: Mapping[str, Any],
        views: Sequence[Mapping[str, Any]],
        raw_payload: Mapping[str, Any],
    ) -> list[str]:
        """文字框已知但裁不出可用正方形（中文铺满）的变种导出键。"""
        key_by_sku: dict[str, str] = {}
        records = raw_payload.get("source_variant_records")
        if isinstance(records, list):
            for record in records:
                if not isinstance(record, Mapping):
                    continue
                sku = str(record.get("sku_id") or record.get("source_sku_id") or "").strip()
                key = variant_export_key(record)
                if sku and key:
                    key_by_sku[sku] = key
        sizes: dict[str, tuple[int, int]] = {}
        for view in views:
            key = key_by_sku.get(str(view.get("sku_id") or "").strip())
            if not key:
                continue
            try:
                sizes[key] = (int(view.get("width") or 0), int(view.get("height") or 0))
            except (TypeError, ValueError):
                continue
        keys: list[str] = []
        for key, raw_boxes in (sku_availability.text_boxes_map(stored) or {}).items():
            width, height = sizes.get(key, (0, 0))
            if width <= 0 or height <= 0:
                continue
            boxes = sku_availability.parse_boxes(raw_boxes)
            if boxes and find_text_free_square(width, height, boxes) is None:
                keys.append(key)
        return sorted(keys)

    def _row_sku_availability(
        self,
        draft_id: int,
        workspace_id: str,
        drafts_by_id: Mapping[int, Mapping[str, Any]],
    ) -> dict[str, Any]:
        """该草稿的规格图可用性结论（用预加载草稿，避免逐条查库）。

        返回 ``resolve_draft_usable`` 的口径（``judged``/``clean``/``usable_source``/
        ``reason``），外加 ``chinese_variant_keys``：判定有效时检出中文、导出应整行剔除的
        SKU 变种键。未判定 / 口径放宽 / 指纹失效一律按未判定返回（不剔除任何行）。
        """
        draft = drafts_by_id.get(draft_id) or {}
        stored = sku_availability.load(draft.get("sku_availability_raw"))
        if (
            not stored
            or bool(stored.get("scope_relaxed"))
            or str(stored.get("status") or "") not in sku_availability.DECIDED_STATUSES
        ):
            return sku_availability.resolve_draft_usable(None, current_fingerprint=None)
        if self.media_assets is None:
            return sku_availability.resolve_draft_usable(
                stored, current_fingerprint=None, fingerprint_error=True,
            )
        try:
            groups = self.media_assets.list_draft_media(workspace_id, int(draft_id))
            views, _relaxed = sku_availability.keep_active_sku_views(
                groups.get("sku", []), draft.get("raw_payload"),
            )
            current = sku_availability.fingerprint_of(
                [
                    view for view in views
                    if str(view.get("status") or "") == "ready" and str(view.get("asset_id") or "")
                ]
            )
        except Exception:  # noqa: BLE001 - 当前图集读不出来时保守按未判定
            return sku_availability.resolve_draft_usable(
                stored, current_fingerprint=None, fingerprint_error=True,
            )
        result = sku_availability.resolve_draft_usable(stored, current_fingerprint=current)
        if result.get("judged"):
            result["uncropable_variant_keys"] = self._uncropable_variant_keys(
                stored, views, draft.get("raw_payload") or {},
            )
        return result

    def _publish_bytes_best_effort(
        self, content: bytes, content_type: str, workspace_id: str
    ) -> str:
        """把内存字节发布到 COS，返回公网 URL；任何失败都吞掉返回空串。

        用于导出前的规格原图 800×800 规范化兜底：这是锦上添花的物理修正，即便发布失败
        也应保留原图继续导出，绝不能因为「顺手规范化」把整单导出搞挂。复用公共发布回执表
        （同一内容 digest 命中已发布对象则直接复用），成功后才登记 published。
        """
        if self.publisher is None or not content:
            return ""
        digest = hashlib.sha256(content).hexdigest()
        try:
            existing = self.repository.get_publication(workspace_id, digest)
            if existing and existing.get("status") == "published":
                url = self._safe_public_value(existing.get("public_url"))
                if url:
                    return url
            try:
                claim = self.repository.claim_publication(
                    workspace_id, digest, content_type=content_type, byte_size=len(content)
                )
            except PreviewPublicationConflict:
                current = self.repository.get_publication(workspace_id, digest)
                if current and current.get("status") == "published":
                    url = self._safe_public_value(current.get("public_url"))
                    if url:
                        return url
                return ""
            if claim.get("status") == "published":
                url = self._safe_public_value(claim.get("public_url"))
                return url
            token = str(claim.pop("claim_token", ""))
            url = self._publish_with_retry(content, content_type, ".jpg", digest, workspace_id)
            if not self._trusted(url):
                raise ValueError("COS returned an untrusted or non-public image URL")
            self.repository.mark_publication_succeeded(workspace_id, digest, token, url)
            return url
        except Exception:  # noqa: BLE001 - 规范化发布失败不得影响导出主流程
            logger.warning(
                "sku image normalize publish skipped digest=%s", digest[:16], exc_info=True
            )
            return ""

    # ------------------------------------------------------------ SKU 触发式重绘
    def _sku_redraw_targets(
        self, draft: Mapping[str, Any], sku_state: Mapping[str, Any],
    ) -> set[str]:
        """该链接里「原图不能直接用、值得 AI 重绘」的变种导出键。

        只重绘检测确实判不通过的图（非 1:1 / 最小边 < 800 / 检出中文 / 裁不动），判定干净
        且尺寸合格的规格图保持原样——用户明确要求「只对不通过的 SKU 图做重生图处理」。
        结论未判定 / 指纹失效时不重绘：此时根本不知道哪几张不合格，全量生图纯属白烧额度。
        「来源没有 SKU 图」的链接不在这里判：由 ``_sku_redraw_link`` 改用商品主图重绘。
        """
        if not sku_state.get("judged"):
            return set()
        targets = {
            str(key).strip()
            for key in (
                list(sku_state.get("needs_normalize_variant_keys") or [])
                + list(sku_state.get("text_box_variant_keys") or [])
                + list(sku_state.get("uncropable_variant_keys") or [])
            )
            if str(key).strip()
        }
        stored = sku_availability.load(
            draft.get("sku_availability_raw") if isinstance(draft, Mapping) else None
        )
        # ``all_sku_chinese`` 时访问器会隐藏这些键（导出整条回退主图），但重绘恰恰要救它们。
        targets.update(
            str(key).strip()
            for key in (stored.get("chinese_variant_keys") or [])
            if str(key).strip()
        )
        return targets

    def _sku_redraw_link(
        self,
        *,
        draft_id: int,
        records: Sequence[Mapping[str, Any]],
        sku_state: Mapping[str, Any],
        draft: Mapping[str, Any],
        manual_keys: set[str],
        excluded_keys: set[str] | None = None,
        fallback_image: str = "",
        mode: str | None = None,
    ) -> sku_redraw_domain.RedrawLink | None:
        """把一条链接里不合格的规格原图整理成重绘槽位（同图只留一个槽位）。

        来源链接本身没有 SKU 图（``no_sku_image``）时按「用原 SKU 图重绘」的口径退一步：
        用链接的商品主图当参考图重绘，整条链接只建一个槽位（主图），出图后复用给全部变种。

        ``variant_image_mode == "ai"``：整条链接的非人工、未剔除变种全部作为重绘槽位，
        不依赖可用性判定结论；没有 SKU 图的变种退到商品主图当参考图。
        """
        stored = sku_availability.load(
            draft.get("sku_availability_raw") if isinstance(draft, Mapping) else None
        )
        draft_overrides = draft.get("preview_overrides") if isinstance(draft, Mapping) else None
        overrides_map = draft_overrides if isinstance(draft_overrides, Mapping) else {}
        effective_mode = str(
            mode if mode is not None
            else (overrides_map.get("variant_image_mode") or "auto")
        ).strip().lower()
        redraw_all = effective_mode == "ai"
        if redraw_all and overrides_map.get("strict_sku_source"):
            return None
        missing_sku_images = redraw_all or (
            bool(stored) and (
                str(stored.get("reason") or "") == "no_sku_image"
                or int(stored.get("sku_image_count") or 0) <= 0
            )
        )
        targets = self._sku_redraw_targets(draft, sku_state)
        if not redraw_all and not targets and not missing_sku_images:
            return None
        fallback = str(fallback_image or "").strip()
        if not redraw_all and missing_sku_images and not is_safe_external_url(fallback):
            # 连商品主图都拿不到时没有参考图可用，只能回退商品主图。
            return None
        excluded = excluded_keys or set()
        slots: list[sku_redraw_domain.RedrawSlot] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            key = variant_export_key(record)
            # 已被剔除的变种不会进表格，重绘它们纯属浪费生图额度。
            if not key or key in manual_keys or key in excluded:
                continue
            if not redraw_all and not missing_sku_images and key not in targets:
                continue
            image = str(record.get("image_url") or "").strip()
            if not image:
                if not missing_sku_images:
                    continue
                image = fallback
            if not is_safe_external_url(image):
                if not (redraw_all and is_safe_external_url(fallback)):
                    continue
                image = fallback
            slots.append(
                sku_redraw_domain.RedrawSlot(
                    draft_id=int(draft_id), variant_key=key, image_url=image,
                )
            )
        if not slots:
            return None
        return sku_redraw_domain.RedrawLink(draft_id=int(draft_id), slots=tuple(slots))

    @staticmethod
    def _sku_redraw_link_fallback(draft: Mapping[str, Any]) -> str:
        """无 SKU 图链接的重绘参考图：来源主图（与预检卡片默认展示的主图同源）。"""
        candidates: list[str] = []
        raw = draft.get("raw_payload") if isinstance(draft, Mapping) else None
        if isinstance(raw, Mapping):
            candidates.extend(raw.get("source_image_urls") or [])
            candidates.append(raw.get("image_url"))
        if isinstance(draft, Mapping):
            candidates.append(draft.get("image_url"))
        for value in candidates:
            url = str(value or "").strip()
            if url and is_safe_external_url(url):
                return url
        return ""

    @staticmethod
    def _sku_redraw_budget_key(workspace_id: str, task_id: int, draft_id: int) -> str:
        """生图额度按任务计（同一批链接共用 20 次），无任务时按草稿计。"""
        if int(task_id or 0) > 0:
            return f"{workspace_id}:task:{int(task_id)}"
        return f"{workspace_id}:draft:{int(draft_id)}"

    def apply_sku_redraw_rows(
        self,
        rows: Sequence[dict[str, Any]],
        draft_ids: Sequence[int],
        drafts_by_id: Mapping[int, Mapping[str, Any]],
        workspace_id: str,
        *,
        task_id: int = 0,
    ) -> None:
        """导出收尾：把「检测不通过」的规格图重绘成无文字的 800×800 并回填。

        在既有避让裁剪之后执行：重绘成功的变种覆盖 ``variant_image_urls``，失败/未生成的
        变种保留裁剪结果（裁剪也失败时由原有逻辑回退商品主图）。重绘结果按「一批链接」
        统一编排成四宫格：所有不合格规格图混拼，每 4 张一组，不足 4 张留白补齐。
        来源没有 SKU 图的链接用商品主图当参考图重绘，出图后复用给该链接全部变种。
        """
        service = self.sku_redraw
        if service is None or not rows:
            return
        links: list[sku_redraw_domain.RedrawLink] = []
        # 无 SKU 图链接按商品主图重绘：导出回填时同样要用主图 URL 命中结果。
        fallbacks: dict[int, str] = {}
        for row, draft_id in zip(rows, draft_ids):
            draft = drafts_by_id.get(int(draft_id)) or {}
            overrides = row.get("preview_overrides")
            overrides = overrides if isinstance(overrides, Mapping) else {}
            # 用户主动放弃规格原图（全部用主图）或要求严格用原图时不重绘：这两类都是显式
            # 策略，覆盖它们等于违背操作意图，也白烧生图额度。
            mode = str(overrides.get("variant_image_mode") or "").strip().lower() or None
            if mode == "main" or sku_availability.keep_featured_auto_source(row, mode):
                continue
            draft_overrides = draft.get("preview_overrides") if isinstance(draft, Mapping) else None
            if isinstance(draft_overrides, Mapping) and bool(draft_overrides.get("strict_sku_source")):
                continue
            manual = {
                str(key).strip()
                for key in (overrides.get("variant_image_urls") or {})
                if str(key or "").strip()
            }
            sku_state = self._row_sku_availability(int(draft_id), workspace_id, drafts_by_id)
            fallback = self._sku_redraw_link_fallback(draft)
            fallbacks[int(draft_id)] = fallback
            link = self._sku_redraw_link(
                draft_id=int(draft_id),
                records=row.get("source_variant_records") or [],
                sku_state=sku_state,
                draft=draft,
                manual_keys=manual,
                excluded_keys={
                    str(key).strip()
                    for key in (overrides.get("excluded_variant_keys") or [])
                    if str(key or "").strip()
                },
                fallback_image=fallback,
                mode=mode,
            )
            if link is not None:
                links.append(link)
        if not links:
            return
        budget_key = self._sku_redraw_budget_key(workspace_id, int(task_id or 0), int(draft_ids[0] or 0))
        urls = service.redraw(
            links,
            workspace_id=workspace_id,
            budget_key=budget_key,
            # 导出侧的硬预算：导出收尾还有表格/发布等活要干，不能把整批时间都压在生图上；
            # 超时的组后台继续跑完并写缓存，下次导出/预检直接命中。
            timeout_seconds=max(60.0, float(self.finalize_export_timeout_seconds) * 0.5),
        )
        if not urls:
            return
        # 同一张原图被多个变种共用：按被重绘的那个槽位把结果复用给同图的所有变种。
        by_image: dict[tuple[int, str], str] = {}
        for link in links:
            for slot in link.slots:
                url = urls.get((slot.draft_id, slot.variant_key))
                if url:
                    by_image[(slot.draft_id, slot.image_url)] = url
        applied = 0
        for row, draft_id in zip(rows, draft_ids):
            overrides = row.get("preview_overrides")
            if not isinstance(overrides, dict):
                continue
            resolved = dict(overrides.get("variant_image_urls") or {})
            # 人工换图优先：同图变种被重绘时，不能把人工指定的 URL 顶掉。
            manual_keys = {
                str(key).strip()
                for key in (overrides.get("variant_image_urls") or {})
                if str(key or "").strip()
            }
            changed = False
            for record in row.get("source_variant_records") or []:
                if not isinstance(record, Mapping):
                    continue
                key = variant_export_key(record)
                if not key or key in manual_keys:
                    continue
                record_image = str(record.get("image_url") or "").strip()
                if not record_image:
                    # 无 SKU 图的变种用链接主图重绘，按主图 URL 命中同一张成品。
                    record_image = fallbacks.get(int(draft_id), "")
                url = by_image.get((int(draft_id), record_image))
                if url and resolved.get(key) != url:
                    resolved[key] = url
                    changed = True
                    applied += 1
            if changed:
                overrides["variant_image_urls"] = resolved
        if applied:
            logger.info(
                "sku redraw export applied draft=%s variants=%d groups=%d",
                list(draft_ids), applied, len(links),
            )

    def sku_redraw_preview(
        self, draft_id: int, variant_key: str, workspace_id: str, *, mode: str | None = None,
        task_id: int | None = None,
    ) -> bytes | None:
        """预检单图：命中 AI 重绘目标时返回重绘成品（缓存优先，未生成则现场生成一次）。

        ``mode`` 为预检页当前选择的策略（可能尚未落库）；缺省沿用草稿里已保存的策略。
        """
        service = self.sku_redraw
        if service is None:
            return None
        groups, budget_key = self._sku_redraw_groups_for_draft(
            int(draft_id), workspace_id, mode=mode, task_id=task_id,
        )
        if not groups:
            return None
        # 同图多变种：非槽位变种按原图 URL 命中同一格成品（结果本来就完全相同）。
        image_url = ""
        draft: Mapping[str, Any] = {}
        try:
            draft = (
                self.product_repository.get_draft(
                    int(draft_id), workspace_id=workspace_id,
                )
                or {}
            )
            raw_payload = draft.get("raw_payload")
            if isinstance(raw_payload, Mapping):
                for record in raw_payload.get("source_variant_records") or []:
                    if isinstance(record, Mapping) and variant_export_key(record) == str(variant_key):
                        image_url = str(record.get("image_url") or "").strip()
                        break
        except Exception:  # noqa: BLE001 - 取不到原图地址时只按变种键匹配
            image_url = ""
        if not image_url and draft:
            # 无 SKU 图的变种建组时以商品主图当参考图：用同一兜底地址命中同图成品。
            image_url = self._sku_redraw_link_fallback(draft)
        for group in groups:
            matched = any(
                slot.variant_key == str(variant_key) for slot in group.slots
            ) or bool(
                image_url and any(cell.slot is not None and cell.image_url == image_url for cell in group.cells)
            )
            if not matched:
                continue
            try:
                return service.preview_panel(
                    group, str(variant_key), workspace_id=workspace_id,
                    budget_key=budget_key, image_url=image_url,
                )
            except Exception:  # noqa: BLE001 - 重绘失败一律回退避让裁剪
                logger.warning("sku redraw preview failed draft=%s", draft_id, exc_info=True)
                return None
        return None

    def cached_sku_redraw_urls(
        self,
        draft: Mapping[str, Any],
        records: Sequence[Mapping[str, Any]],
        workspace_id: str,
    ) -> dict[str, str]:
        """成品库/发布页：该链接已生成的重绘成品 → 公网 URL（变种导出键 → URL）。

        只读本地缓存并复用公共发布回执表，不触发生图，不额外消耗积分。规则与预检/导出
        一致：严格原图、全部用主图、人工改图与已剔除的变种都不被覆盖；同图多变种与
        无 SKU 图链接共用同一张成品。
        """
        service = self.sku_redraw
        if service is None or not records:
            return {}
        overrides = draft.get("preview_overrides") if isinstance(draft, Mapping) else None
        overrides = overrides if isinstance(overrides, Mapping) else {}
        if str(overrides.get("variant_image_mode") or "auto").strip().lower() == "main":
            return {}
        if bool(overrides.get("strict_sku_source")):
            return {}
        manual_keys = {
            str(key).strip()
            for key in (overrides.get("variant_image_urls") or {})
            if str(key or "").strip()
        }
        excluded_keys = {
            str(key).strip()
            for key in (overrides.get("excluded_variant_keys") or [])
            if str(key or "").strip()
        }
        try:
            draft_id = int(draft.get("id") or 0)
        except (TypeError, ValueError):
            draft_id = 0
        if draft_id <= 0:
            return {}
        try:
            panels = service.cached_panels_for_draft(draft_id)
        except Exception:  # noqa: BLE001 - 缓存读失败按未重绘处理
            logger.warning("sku redraw cache scan failed draft=%s", draft_id, exc_info=True)
            return {}
        if not panels:
            return {}
        panel_urls: dict[str, str] = {}
        for variant_key, content in panels.items():
            url = self._publish_bytes_best_effort(content, "image/jpeg", workspace_id)
            if url:
                panel_urls[variant_key] = url
        if not panel_urls:
            return {}
        fallback = self._sku_redraw_link_fallback(draft)
        records_by_key: dict[str, Mapping[str, Any]] = {}
        for record in records:
            if not isinstance(record, Mapping):
                continue
            key = variant_export_key(record)
            if key:
                records_by_key[key] = record
        by_image: dict[str, str] = {}
        panel_fallback_url = ""
        for variant_key, url in panel_urls.items():
            record = records_by_key.get(variant_key)
            record_image = str((record or {}).get("image_url") or "").strip()
            image = record_image or fallback
            if image:
                by_image.setdefault(image, url)
            if record is not None and not record_image and not panel_fallback_url:
                panel_fallback_url = url
        resolved: dict[str, str] = {}
        for record in records:
            if not isinstance(record, Mapping):
                continue
            key = variant_export_key(record)
            if not key or key in manual_keys or key in excluded_keys:
                continue
            url = panel_urls.get(key)
            if not url:
                record_image = str(record.get("image_url") or "").strip()
                image = record_image or fallback
                url = by_image.get(image, "") if image else ""
                if not url and not record_image:
                    url = panel_fallback_url
            if url:
                resolved[key] = url
        return resolved

    def redraw_task_sku_images(self, task_id: int, *, workspace_id: str) -> int:
        """处理阶段预热：按任务全体链接生成 SKU 重绘图并落盘缓存（不发布）。

        用户口径（2026-12-15）：SKU 规格图重做属于「生图环节」，任务出图完成后就该生成，
        预检/导出只复用成品，不再等用户点确认才现场生图。这里不发布公网 URL（预检单图
        与导出回填时再发布），也不改导出口径——命中缓存的组不会重复付费。
        """
        service = self.sku_redraw
        if service is None or int(task_id or 0) <= 0:
            return 0
        try:
            links = self._sku_redraw_links(int(task_id), None, workspace_id)
        except Exception:  # noqa: BLE001 - 任务/草稿读失败时跳过预热，回退预检生成
            logger.warning("sku redraw task links failed task=%s", task_id, exc_info=True)
            return 0
        if not links:
            return 0
        results = service.redraw(
            links,
            workspace_id=workspace_id,
            budget_key=self._sku_redraw_budget_key(workspace_id, int(task_id), 0),
            publish=False,
        )
        return len(results)

    def _sku_redraw_groups_for_draft(
        self, draft_id: int, workspace_id: str, *, mode: str | None = None,
        task_id: int | None = None,
    ) -> tuple[list[sku_redraw_domain.RedrawGroup], str]:
        """预检侧的重绘分组：与导出同一套编排（有任务时按整批链接配对）。"""
        service = self.sku_redraw
        if service is None:
            return [], ""
        if task_id is None:
            try:
                item = self.product_repository.latest_task_item_for_draft(draft_id, workspace_id)
                task_id = int((item or {}).get("task_id") or 0)
            except Exception:  # noqa: BLE001 - 查不到任务时退化为单链接编排
                task_id = 0
        budget_key = self._sku_redraw_budget_key(workspace_id, task_id, draft_id)
        override_mode = str(mode or "").strip().lower()
        if override_mode not in {"auto", "source", "main", "ai"}:
            override_mode = ""
        mode = ""
        try:
            draft = self.product_repository.get_draft(int(draft_id), workspace_id) or {}
            draft_overrides = draft.get("preview_overrides") if isinstance(draft, Mapping) else None
            if isinstance(draft_overrides, Mapping):
                mode = str(draft_overrides.get("variant_image_mode") or "").strip().lower()
        except Exception:  # noqa: BLE001 - 读不到草稿时按未指定模式缓存
            mode = ""
        cache_key = (str(workspace_id), task_id, int(draft_id), override_mode or mode)
        now = time.monotonic()
        with self._sku_redraw_plan_lock:
            cached = self._sku_redraw_plan_cache.get(cache_key)
        if cached is not None and cached[0] > now:
            return list(cached[1]), budget_key
        links = self._sku_redraw_links(
            task_id, draft_id, workspace_id, mode_override=override_mode or None,
        )
        groups = service.plan(links, budget_key=budget_key)
        with self._sku_redraw_plan_lock:
            self._sku_redraw_plan_cache[cache_key] = (now + 120.0, list(groups))
            if len(self._sku_redraw_plan_cache) > 256:
                self._sku_redraw_plan_cache.clear()
        return groups, budget_key

    def _sku_redraw_links(
        self,
        task_id: int,
        draft_id: int | None,
        workspace_id: str,
        *,
        mode_override: str | None = None,
    ) -> list[sku_redraw_domain.RedrawLink]:
        """按任务收集各链接的重绘槽位；任务不可用时只收集当前链接。"""
        items: list[Mapping[str, Any]] = []
        task_settings = None
        if task_id:
            try:
                task = self.product_repository.get_task(int(task_id), workspace_id)
            except Exception:  # noqa: BLE001 - 任务读失败按单链接处理
                task = None
            task_settings = (task or {}).get("settings")
            items = [
                item for item in (task or {}).get("items") or []
                if item.get("product_draft_id") is not None
            ]
        if not items and draft_id is not None:
            items = [{"product_draft_id": int(draft_id)}]
        draft_ids = [int(item["product_draft_id"]) for item in items]
        if draft_id is not None and int(draft_id) not in draft_ids:
            draft_ids.append(int(draft_id))
        try:
            drafts_by_id = {
                int(draft["id"]): draft
                for draft in self.product_repository.get_drafts(
                    draft_ids, workspace_id=workspace_id
                )
            }
        except Exception:  # noqa: BLE001 - 草稿读失败时无法重绘，回退裁剪
            return []
        links: list[sku_redraw_domain.RedrawLink] = []
        for item in items:
            current_id = int(item.get("product_draft_id") or 0)
            draft = drafts_by_id.get(current_id) or {}
            result = item.get("result") if isinstance(item.get("result"), Mapping) else {}
            records = result.get("source_variant_records")
            if not records:
                raw_payload = draft.get("raw_payload")
                if isinstance(raw_payload, Mapping):
                    records = raw_payload.get("source_variant_records")
            if not records:
                continue
            overrides = draft.get("preview_overrides")
            overrides = overrides if isinstance(overrides, Mapping) else {}
            # 与导出侧同口径：用户主动选「全用主图」或严格只用原图时不重绘，避免白烧额度。
            mode = str(overrides.get("variant_image_mode") or "auto").strip().lower()
            if mode_override and draft_id is not None and current_id == int(draft_id):
                mode = mode_override
            if mode == "main" or sku_availability.keep_featured_auto_source(result, mode, task_settings):
                continue
            if bool(overrides.get("strict_sku_source")):
                continue
            sku_state = self._row_sku_availability(current_id, workspace_id, drafts_by_id)
            link = self._sku_redraw_link(
                draft_id=current_id,
                records=records,
                sku_state=sku_state,
                draft=draft,
                manual_keys={
                    str(key).strip()
                    for key in (overrides.get("variant_image_urls") or {})
                    if str(key or "").strip()
                },
                excluded_keys={
                    str(key).strip()
                    for key in (overrides.get("excluded_variant_keys") or [])
                    if str(key or "").strip()
                },
                fallback_image=self._sku_redraw_link_fallback(draft),
                mode=mode,
            )
            if link is not None:
                links.append(link)
        return links

    def _normalize_sku_source_images(
        self,
        *,
        records: Sequence[Mapping[str, Any]],
        overrides: dict[str, Any],
        sku_state: Mapping[str, Any],
        draft: Mapping[str, Any],
        workspace_id: str,
        main_image: str = "",
    ) -> None:
        """导出前把规格原图重构成店小秘可用的 800×800 方图。

        店小秘要求变种预览图 1:1 且 ≥ 800px，否则整单发布失败。这里在导出前对两类规格
        原图做重构，发布到 COS 后覆写对应变种的 ``variant_image_urls``：

        1. iOS 不合尺寸（非 1:1 或最小边 < 800）：白底补方 + LANCZOS 放大；
        2. 检出中文但文字位置已知（``sku_text_boxes``）：先在不含中文的区域裁出最大正方形，
           再同样补方放大 —— 把「检出中文 = 整条回退商品主图」救济成「保留规格原图」。

        同一链接统一比例：裁剪边长只取原图短边的整分位，且整条链接取其中一个缩放系数的
        最小值（``_SKU_CROP_SCALE_REFERENCE``），避免一条链接里有的变种看着大、有的小。

        成本闸门：重构是整个导出链路里唯一按 SKU 数量线性增长的上传成本，因此每个链接
        最多处理前 ``_SKU_NORMALIZE_LIMIT_PER_DRAFT`` 个变种；超出上限（或上限为 0）的变种
        不再下载/重编码/上传，直接覆写成商品主图地址，保证店小秘仍能整单导入。

        跳过条件（任一）：
        - 严格模式（``strict_sku_source``）：不合格原图已在预检判不可用并回退主图；
        - 结论未判定 / 不可用（``usable_source`` 为假）：导出会整条回退主图；
        - 「全部使用主图」（``variant_image_mode=main``）：用户主动放弃规格原图；
        - 无命中键 / 无发布器。
        人工逐个 SKU 换过图的变种优先，不被覆盖。
        """
        draft_overrides = draft.get("preview_overrides") if isinstance(draft, Mapping) else None
        if isinstance(draft_overrides, Mapping) and bool(draft_overrides.get("strict_sku_source")):
            return
        # 「全部使用主图」会把变种预览图强制成商品主图；「AI 生成图」全部由重绘成品替代。
        # 此时若再写入规格原图规范化结果，反而会把用户主动放弃的原图「复活」，必须跳过。
        if str(overrides.get("variant_image_mode") or "auto").strip().lower() in {"main", "ai"}:
            return
        if not (bool(sku_state.get("judged")) and bool(sku_state.get("usable_source"))):
            return
        needs = {
            str(key).strip()
            for key in (sku_state.get("needs_normalize_variant_keys") or [])
            if str(key or "").strip()
        }
        text_boxes = {
            str(key).strip(): _parse_sku_text_boxes(value)
            for key, value in (sku_state.get("sku_text_boxes") or {}).items()
            if str(key or "").strip()
        }
        targets = needs | set(text_boxes)
        if not targets or self.publisher is None:
            return
        limit = _SKU_NORMALIZE_LIMIT_PER_DRAFT
        # 超出上限的变种回退主图；主图地址不可用时宁可保留原图，也不写脏值。
        fallback_main = main_image.strip() if self._safe_public_value(main_image) else ""
        resolved = dict(overrides.get("variant_image_urls") or {})
        draft_id = draft.get("id") if isinstance(draft, Mapping) else ""
        # 先只下载与算尺寸，拿到整条链接的缩放参考后再统一出图。
        pending: list[tuple[str, bytes, float, float]] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            key = variant_export_key(record)
            if not key or key not in targets:
                continue
            source = str(record.get("image_url") or "").strip()
            if not source or not is_safe_external_url(source):
                continue
            if str(resolved.get(key) or "").strip():
                continue  # 人工换图优先
            try:
                fetched = self.public_image_fetcher(source)
                content = bytes(fetched.content)
            except Exception:  # noqa: BLE001 - 单张规格图取图失败不影响其余变种
                logger.warning("sku image refetch failed key=%s", key, exc_info=True)
                continue
            pending.append((key, content, 0.0, 0.0))

        # 同一链接统一尺度：取各变种「裁剪后短边」的最小值作为整条链接的统一基准，所有
        # 变种先等比缩到该尺寸再补白成方图，最后统一放大到 800×800。这样一条链接里各变种
        # 的商品落在同一像素画布上，占比一致（900 方图会按基准缩小，600 竖图裁出 600 后
        # 不缩），不会出现有的变种商品看着大、有的小。
        sides = [
            self._square_side(content, text_boxes.get(key))
            for key, content, _w, _h in pending
        ]
        sides = [side for side in sides if side > 0]
        reference = min(sides) if sides else 0

        changed = False
        attempted = 0
        capped: list[str] = []
        uncropable: list[str] = []
        cropped: list[str] = []
        for key, content, _w, _h in pending:
            if attempted >= limit:
                if fallback_main:
                    resolved[key] = fallback_main
                    changed = True
                    capped.append(key)
                continue
            boxes = text_boxes.get(key)
            # 文字框已知但裁不开（会切掉太多主体）：改回商品主图，绝不把带中文的原图送进
            # 店小秘。这一步不下载后重编码、不上传图床，因此不占「每链接 N 张」的额度。
            if boxes and fallback_main:
                size = self._image_size(content)
                if not size or find_text_free_square(size[0], size[1], boxes) is None:
                    resolved[key] = fallback_main
                    changed = True
                    uncropable.append(key)
                    continue
            attempted += 1
            try:
                normalized = _normalize_sku_image_800(
                    content,
                    text_boxes=boxes,
                    reference_short_side=reference,
                )
                if not normalized:
                    continue
                url = self._publish_bytes_best_effort(normalized, "image/jpeg", workspace_id)
                if url and self._trusted(url):
                    resolved[key] = url
                    changed = True
                    if boxes:
                        cropped.append(key)
            except Exception:  # noqa: BLE001 - 单张规格图重构失败不影响其余变种
                logger.warning("sku image normalize skipped key=%s", key, exc_info=True)
        if capped:
            logger.info(
                "sku image normalize capped draft=%s limit=%s keys=%s",
                draft_id, limit, capped,
            )
        if cropped:
            logger.info("sku image text-cropped draft=%s keys=%s", draft_id, cropped)
        if uncropable:
            logger.info("sku image text-uncropable draft=%s keys=%s", draft_id, uncropable)
        if changed:
            overrides["variant_image_urls"] = resolved

    @staticmethod
    def _image_size(content: bytes) -> tuple[int, int] | None:
        if Image is None:
            return None
        try:
            with Image.open(BytesIO(content)) as image:
                width, height = int(image.size[0]), int(image.size[1])
        except Exception:  # noqa: BLE001 - 解不开的图由后续规范化整体跳过
            return None
        return (width, height) if width > 0 and height > 0 else None

    @classmethod
    def _square_side(
        cls, content: bytes, boxes: Sequence[tuple[int, int, int, int]] | None,
    ) -> int:
        """该图最终可用于出图的短边：需要裁字时取裁剪正方形边长，否则取原图短边。

        「需要裁字」与 ``_normalize_sku_image_800`` 内部判定保持一致：裁不下来（会切掉
        太多主体）时按整图处理，因此这里同样返回原图短边。
        """
        size = cls._image_size(content)
        if not size:
            return 0
        width, height = size
        if boxes:
            square = find_text_free_square(width, height, boxes)
            if square is not None:
                return int(square[2] - square[0])
        return int(min(width, height))

    def sku_scale_reference(
        self, draft: Mapping[str, Any], workspace_id: str,
    ) -> int:
        """整条链接的统一出图短边：各变种裁剪后短边的最小值（导出侧同口径）。

        预检页单看一张图时也要拿到和导出相同的基准，否则预览会比成品「大一圈」。
        取图失败的变种直接跳过，不影响其余变种；全失败时返回 0（按原图短边出图）。
        """
        stored = sku_availability.load(draft.get("sku_availability_raw"))
        boxes_map = stored.get("sku_text_boxes") or {}
        raw_payload = draft.get("raw_payload") or {}
        if not isinstance(raw_payload, Mapping):
            return 0
        sides: list[int] = []
        for record in raw_payload.get("source_variant_records") or []:
            if not isinstance(record, Mapping):
                continue
            key = variant_export_key(record)
            if not key or key not in boxes_map:
                continue
            source = str(record.get("image_url") or "").strip()
            if not source or not is_safe_external_url(source):
                continue
            try:
                content = bytes(self.public_image_fetcher(source).content)
            except Exception:  # noqa: BLE001 - 单张取图失败不参与基准计算
                continue
            side = self._square_side(content, sku_availability.text_boxes_for(stored, key))
            if side > 0:
                sides.append(side)
        return min(sides) if sides else 0

    def _source_main_fallback(
        self,
        draft_id: int,
        result: Mapping[str, Any],
        workspace_id: str,
        drafts_by_id: Mapping[int, Mapping[str, Any]] | None = None,
    ) -> str:
        """Return the first public source image as a final main-image fallback.

        商品图片生成失败或未在预检中选择主图时，导出主图回退到来源主图，
        保证预检可以一键导出（与「强制入库回退来源图」语义一致）。
        """
        candidates: list[str] = [
            str(value or "").strip()
            for value in (result.get("source_image_urls") or [])
            if str(value or "").strip()
        ]
        if not candidates:
            draft = None
            if drafts_by_id is not None:
                draft = drafts_by_id.get(int(draft_id or 0))
            else:
                try:
                    draft = self.product_repository.get_draft(draft_id, workspace_id)
                except Exception:
                    draft = None
            if isinstance(draft, Mapping):
                candidates.append(str(draft.get("image_url") or "").strip())
                raw = draft.get("raw_payload")
                if isinstance(raw, Mapping):
                    candidates.extend(
                        str(value or "").strip()
                        for value in raw.get("source_image_urls") or []
                        if str(value or "").strip()
                    )
        for candidate in candidates:
            if self._safe_public_value(candidate):
                return candidate
        return ""

    def _snapshot_current(
        self,
        task_id: int,
        snapshot: list[dict[str, Any]],
        workspace_id: str,
    ) -> bool:
        task = self.product_repository.get_task(int(task_id), workspace_id)
        if task is None:
            return False
        items_by_draft = {
            int(item["product_draft_id"]): item
            for item in task.get("items") or []
            if item.get("product_draft_id") is not None
        }
        # 一次性批量加载校验所需草稿，避免逐条 get_draft 的 N+1 串行查询
        # 在并发任务下被 SQLite 锁拖慢数分钟（发布成功却卡在收尾的主因之一）。
        draft_ids = [int(entry.get("product_draft_id") or 0) for entry in snapshot]
        drafts_by_id = {
            int(draft["id"]): draft
            for draft in self.product_repository.get_drafts(
                draft_ids, workspace_id=workspace_id
            )
        }
        for entry in snapshot:
            draft = drafts_by_id.get(int(entry.get("product_draft_id") or 0))
            if draft is None or int(draft.get("preview_revision") or 0) != int(
                entry.get("preview_revision") or -1
            ):
                return False
            item = items_by_draft.get(int(entry.get("product_draft_id") or 0))
            if item is None or task_item_result_version(
                item.get("result") or {}
            ) != str(entry.get("result_version") or "").casefold():
                return False
        return True

    def _preview_url(self, asset: Mapping[str, Any]) -> str:
        # 本地文件优先：图床（COS）可能被内容合规封禁（HTTP 451），而 managed
        # 原图一直都在本地；公网地址降级为本地不可用时的兜底，展示与发布都走本地。
        managed = str(asset.get("managed_path") or "").strip()
        if managed:
            try:
                self.assets.require_workspace_preview_asset(
                    managed,
                    workspace_id=str(asset.get("workspace_id") or ""),
                )
            except (ValueError, OSError):
                # Compatibility for a former canvas acceptance path which stored
                # this API display URL in ``managed_path``.  Resolve only an
                # asset from the same task/draft/workspace; a browser URL never
                # becomes a storage authority.
                referenced_id = self._preview_asset_id(managed)
                referenced = (
                    self.repository.get_asset(
                        referenced_id, str(asset.get("workspace_id") or "")
                    )
                    if referenced_id
                    else None
                )
                if (
                    referenced is not None
                    and str(referenced.get("id") or "") != str(asset.get("id") or "")
                    and int(referenced.get("task_id") or 0) == int(asset.get("task_id") or 0)
                    and int(referenced.get("product_draft_id") or 0)
                    == int(asset.get("product_draft_id") or 0)
                ):
                    return self._preview_url(referenced)
                # 本地文件不可用（搬迁/删除）时落到下面的公网/来源兜底
            else:
                expires = ((int(time.time()) // 3600) + 2) * 3600
                query = urlencode(
                    {
                        "workspace_id": str(asset.get("workspace_id") or ""),
                        "expires": expires,
                        "signature": self._asset_access_signature(asset, expires),
                    }
                )
                return (
                    "/api/product-processing/preview/assets/"
                    f"{str(asset.get('id') or '')}/content?{query}"
                )
        public = self._safe_public_value(asset.get("public_url"))
        if public:
            return public
        source = str(asset.get("source_url") or "").strip()
        return source if is_safe_external_url(source) else ""

    def _grid_summary_media_id(
        self,
        result: Mapping[str, Any],
        assets: Sequence[Mapping[str, Any]],
    ) -> str:
        """四宫格拼图对应的统一媒体 id；没有/认不出返回空串。

        拼图只用于生成阶段的结构校验与传输，展示层只给用户 4 张拆好的轮播图。
        兼容三种存量写法：预览资产地址、统一媒体地址、原始存储路径。
        """
        value = str(result.get("grid_image_summary_path") or "").strip()
        if not value:
            return ""
        summary_asset_id = self._preview_asset_id(value)
        if summary_asset_id:
            for asset in assets:
                if str(asset.get("id") or "") == summary_asset_id:
                    return str(asset.get("media_asset_id") or "")
        marker = "/media-assets/"
        if marker in value:
            media_id = value.split(marker, 1)[1].split("/", 1)[0].split("?", 1)[0]
            return media_id if media_id else ""
        for asset in assets:
            if value in {
                str(asset.get("managed_path") or "").strip(),
                str(asset.get("source_url") or "").strip(),
            }:
                return str(asset.get("media_asset_id") or "")
        return ""

    @staticmethod
    def _preview_asset_id(value: str) -> str:
        try:
            parts = urlsplit(str(value or "")).path.rstrip("/").split("/")
        except ValueError:
            return ""
        if len(parts) >= 3 and parts[-3] == "assets" and parts[-1] == "content":
            return parts[-2]
        return ""

    @staticmethod
    def _asset_access_signature(asset: Mapping[str, Any], expires: int) -> str:
        secret = str(asset.get("access_token") or "")
        if not secret:
            return ""
        message = "\n".join(
            (
                str(asset.get("id") or ""),
                str(asset.get("workspace_id") or ""),
                str(int(expires)),
            )
        ).encode("utf-8")
        return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    @staticmethod
    def _safe_public_value(value: Any) -> str:
        normalized = str(value or "").strip()
        return normalized if normalized.lower().startswith("https://") and is_safe_external_url(normalized) else ""

    def _trusted(self, value: Any) -> bool:
        normalized = self._safe_public_value(value)
        if not normalized:
            return False
        try:
            return bool(self.trusted_public_url(normalized))
        except Exception:
            return False

    def _public_run(self, run: Mapping[str, Any]) -> dict[str, Any]:
        task_id = int(run.get("task_id") or 0)
        run_id = str(run.get("id") or "")
        ready = bool(run.get("status") == "completed" and run.get("workbook_path"))
        return {
            "id": run_id,
            "task_id": task_id,
            "status": str(run.get("status") or "queued"),
            "workbook_format": str(run.get("workbook_format") or "dxm"),
            "total_count": int(run.get("total_count") or 0),
            "published_count": int(run.get("published_count") or 0),
            "failed_count": int(run.get("failed_count") or 0),
            "saved_items": [
                {
                    "product_draft_id": int(entry.get("product_draft_id") or 0),
                    "preview_revision": int(entry.get("preview_revision") or 0),
                    "result_version": str(entry.get("result_version") or ""),
                    "overrides": deepcopy(entry.get("overrides") or {}),
                    "manifest": deepcopy(entry.get("manifest") or {}),
                }
                for entry in run.get("snapshot") or []
            ],
            "errors": [
                {
                    "content_hash": str(error.get("content_hash") or ""),
                    **{
                        key: deepcopy(error[key])
                        for key in ("asset_id", "product_draft_id", "affected_assets")
                        if key in error
                    },
                    "code": str(error.get("code") or "preview_finalize_failed"),
                    "message": str(error.get("message") or "")[:240],
                }
                for error in run.get("errors") or []
                if isinstance(error, Mapping)
            ],
            "workbook_ready": ready,
            "file": Path(str(run.get("workbook_path") or "")).name if ready else "",
            "row_count": int(run.get("row_count") or 0),
            "product_count": int(run.get("product_count") or 0),
            "created_at": str(run.get("created_at") or ""),
            "download": (
                f"/api/product-processing/tasks/{task_id}/preview/finalize/{run_id}/download"
                if ready
                else ""
            ),
            # 该次导出已生成过哪些妙手模板：妙手是从快照「现场生成」的、不登记新记录，
            # 但文件会一直留在该 run 的目录里。历史导出据此把它列出来，用户可直接重新下载
            # 而不用再生成一次（2026-10-16）。
            "miaoshou_generated": self._miaoshou_generated_kinds(run, task_id),
        }

    def _miaoshou_generated_kinds(
        self, run: Mapping[str, Any], task_id: int
    ) -> list[str]:
        """该次导出已生成过哪些妙手模板（服饰类/非服饰类），按磁盘上文件是否存在判断。"""
        if str(run.get("status") or "") != "completed":
            return []
        kinds: list[str] = []
        for kind in (MS_KIND_APPAREL, MS_KIND_GENERAL):
            try:
                path = self._miaoshou_destination(run, task_id, kind)
            except (FileNotFoundError, OSError):
                return kinds
            if path.is_file():
                kinds.append(kind)
        return kinds

    @staticmethod
    def _bounded_error(exc: Exception) -> str:
        return (str(exc).replace("\r", " ").replace("\n", " ").strip() or type(exc).__name__)[:240]
