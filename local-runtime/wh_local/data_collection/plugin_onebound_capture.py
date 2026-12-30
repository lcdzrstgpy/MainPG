"""Session-scoped, short-lived 1688/Taobao capture batches for the browser plugin.

The browser sends only public 1688/Taobao URLs.  Provider credentials, the
provider instance, and daily budget guard stay in this local runtime and are
created at most once for a started batch.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query
from pydantic import ValidationError

from ..sensitive_words import (
    candidate_matches_sensitive_word,
    read_sensitive_words,
)
from ..weight_filter import active_weight_limit, weight_limit_message
from .link_collection import canonical_platform_url
from .normalizer import normalize_detail_response
from .plugin_queue import DataCollectionPluginQueue
from .plugin_onebound_capture_repository import PluginOneBoundCaptureRepository
from .service import DailySelectionActor, _platform_config


_TTL_SECONDS = 30 * 60
_MAX_BATCHES_PER_IDENTITY = 2
_MAX_URLS_PER_BATCH = 80
_MAX_DETAIL_CONCURRENCY = 3
_DETAIL_CALL_SEMAPHORE = threading.BoundedSemaphore(_MAX_DETAIL_CONCURRENCY)

# 万邦接口常见业务错误码 → 面向用户的中文原因（用于插件采集失败诊断）。
# 只映射已知、稳定的错误码；其它内容一律走兜底文案，避免暴露上游字段。
_UPSTREAM_ERROR_REASONS: dict[str, str] = {
    "item-not-found": "商品不存在或已下架，万邦未收录该商品",
    "item-not-exist": "商品不存在或已下架，万邦未收录该商品",
    "item-closed": "商品已下架，万邦未返回数据",
    "no-permission": "万邦接口无权访问该商品",
    "rate-limit": "万邦接口调用过于频繁，请稍后重试",
    "rate_limit": "万邦接口调用过于频繁，请稍后重试",
    "bucket-limit": "万邦接口调用次数已达上限",
}
_PROVIDER_ERROR_REASONS: dict[str, str] = {
    "timeout": "万邦接口请求超时",
    "upstream_failed": "万邦接口返回失败",
    "no_results": "万邦未返回该商品数据",
    "rate_limited": "万邦接口调用过于频繁，请稍后重试",
    "quota_exhausted": "万邦接口额度已用完",
    "authentication_failed": "万邦接口鉴权失败",
    "invalid_request": "万邦接口参数校验失败",
    "provider_disabled": "万邦采集服务未启用",
}
# OneBound 顶层数值业务错误码（error_code 字段）→ 面向用户的原因。
# 只映射文档核对过的稳定码；其它数值码由上游 reason 兜底展示。
_ONE_BOUND_ERROR_REASONS: dict[str, str] = {
    "4000": "万邦接口调用失败（业务错误）",
    "4001": "万邦接口参数或授权异常",
    "4002": "万邦接口请求被拒绝",
    "4003": "万邦接口数据异常",
    "4005": "万邦接口无权访问该商品（接口未开通/受限类目）",
    "0800": "万邦接口无权访问该商品（无数据权限）",
}
_UPSTREAM_ERROR_CODE_RE = re.compile(r"^[a-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class PluginOneBoundCaptureDependencies:
    """Host-owned adapters shared with the other data-collection paths."""

    plugin_queue: DataCollectionPluginQueue
    provider_config_resolver: Callable[[DailySelectionActor], Mapping[str, Any]]
    provider_factory: Callable[[Mapping[str, Any]], Any]
    draft_writer: Any
    budget: Any | None = None
    database_path: str | None = None
    resolve_actor: Callable[..., Any] | None = None


@dataclass
class _Item:
    offer_id: str
    source_url: str
    source_title: str = ""
    status: str = "pending"
    outcome: str = ""
    draft_id: int | None = None
    candidate: Mapping[str, Any] | None = None
    review_status: str = ""
    error_code: str = ""
    message: str = ""
    price_cny: float | None = None
    shop_name: str = ""


@dataclass
class _Batch:
    token: str
    batch_id: str
    actor_id: str
    workspace_id: str
    page_url: str
    expires_at: float
    expires_at_text: str
    items: dict[str, _Item]
    existing_offer_ids: tuple[str, ...]
    platform: str = "1688"
    include_existing: bool = False
    provider: Any | None = None
    started: bool = False
    closing: bool = False
    finished: bool = False
    running_items: int = 0
    fatal_code: str = ""
    fatal_message: str = ""
    final_summary: Mapping[str, Any] | None = None
    materialization_claimed: bool = False
    execution_claimed: bool = False
    expiry_timer: Any | None = None
    condition: threading.Condition = field(default_factory=lambda: threading.Condition(threading.RLock()))


@dataclass
class _CompletedBatch:
    actor_id: str
    workspace_id: str
    summary: Mapping[str, Any]
    cleanup_timer: Any | None = None


@dataclass
class _SkuRepullJob:
    batch_id: str
    actor_id: str
    workspace_id: str
    round: int = 1
    total: int = 0
    done: int = 0
    succeeded: int = 0
    failed: int = 0
    status: str = "running"
    message: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)
    progress_lock: threading.Lock = field(default_factory=threading.Lock)
    updated_at: str = ""

    def to_state(self) -> Mapping[str, Any]:
        return {
            "status": self.status,
            "round": self.round,
            "total": self.total,
            "done": self.done,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "message": self.message,
            "updated_at": self.updated_at,
        }


class PluginOneBoundCaptureService:
    """Owns only ephemeral batch state; product processing owns all drafts."""

    def __init__(
        self,
        dependencies: PluginOneBoundCaptureDependencies,
        *,
        ttl_seconds: float = _TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._dependencies = dependencies
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._timer_factory = timer_factory
        self._repository = PluginOneBoundCaptureRepository(dependencies.database_path) if dependencies.database_path else None
        self._batches: dict[str, _Batch] = {}
        self._completed: dict[str, _CompletedBatch] = {}
        self._sku_repull_jobs: dict[str, _SkuRepullJob] = {}
        self._sku_repull_lock = threading.Lock()
        self._lock = threading.RLock()

    def prepare(
        self, *, session_token: str, page_url: str, source_urls: list[str], include_existing: bool = False
    ) -> Mapping[str, Any]:
        identity = self._identity(session_token)
        return self._prepare_for_identity(
            identity, page_url=page_url, source_urls=source_urls, include_existing=include_existing
        )

    def _prepare_for_identity(
        self,
        identity: Mapping[str, str],
        *,
        page_url: str,
        source_urls: list[str],
        parent_batch_id: str = "",
        include_existing: bool = False,
    ) -> Mapping[str, Any]:
        if not isinstance(page_url, str) or not page_url.strip():
            raise ValueError("page_url is required")
        if not isinstance(source_urls, list) or not source_urls:
            raise ValueError("source_urls must contain at least one URL")
        from .shop_parsing import detect_shop_platform

        platform = detect_shop_platform(source_urls[0])
        normalized: dict[str, tuple[str, str]] = {}
        for source_url in source_urls:
            canonical_url, offer_id = canonical_platform_url(platform, source_url)
            normalized.setdefault(offer_id, (canonical_url, offer_id))

        prepared: dict[str, _Item] = {}
        persisted_items: list[dict[str, str]] = []
        existing: list[str] = []
        for canonical_url, offer_id in tuple(normalized.values())[:_MAX_URLS_PER_BATCH]:
            draft = _onebound_draft_by_candidate(
                self._dependencies.draft_writer.repository,
                f"{platform}:{offer_id}",
                identity["workspace_id"],
            )
            if _is_active_onebound_draft(draft) and not include_existing:
                existing.append(offer_id)
                persisted_items.append({"offer_id": offer_id, "source_url": canonical_url, "status": "skipped", "outcome": "skipped"})
                continue
            prepared[offer_id] = _Item(offer_id=offer_id, source_url=canonical_url)
            persisted_items.append({"offer_id": offer_id, "source_url": canonical_url})

        now = self._clock()
        expires_at = now + self._ttl_seconds
        expiry_text = (datetime.now(timezone.utc) + timedelta(seconds=self._ttl_seconds)).isoformat()
        with self._lock:
            active = sum(
                1
                for batch in self._batches.values()
                if (
                    batch.actor_id == identity["actor_id"]
                    and batch.workspace_id == identity["workspace_id"]
                    and not batch.finished
                )
            )
            if active >= _MAX_BATCHES_PER_IDENTITY:
                raise RuntimeError("at most two active capture batches are allowed")
            token = secrets.token_urlsafe(24)
            batch_id = str(uuid.uuid4())
            batch = _Batch(
                token=token,
                batch_id=batch_id,
                actor_id=identity["actor_id"],
                workspace_id=identity["workspace_id"],
                page_url=page_url.strip(),
                platform=platform,
                expires_at=expires_at,
                expires_at_text=expiry_text,
                items=prepared,
                existing_offer_ids=tuple(existing),
                include_existing=include_existing,
            )
            self._batches[token] = batch
        if self._repository is not None:
            try:
                self._repository.create(
                    batch_id=batch.batch_id, actor_id=batch.actor_id, workspace_id=batch.workspace_id,
                    parent_batch_id=parent_batch_id,
                    page_url=batch.page_url, items=tuple(persisted_items),
                    include_existing=include_existing,
                )
            except Exception:
                with self._lock:
                    if self._batches.get(token) is batch:
                        self._batches.pop(token, None)
                raise
        timer = self._start_timer(self._ttl_seconds, lambda: self._expire_batch(token))
        with self._lock:
            if self._batches.get(token) is batch:
                batch.expiry_timer = timer
            elif hasattr(timer, "cancel"):
                timer.cancel()
        pending_urls = [item.source_url for item in prepared.values()]
        return {
            "ok": True,
            "batch_token": token,
            "batch_id": batch_id,
            "total_count": len(prepared) + len(existing),
            "existing_count": len(existing),
            "pending_count": len(prepared),
            "pending_urls": pending_urls,
            "existing_offer_ids": existing,
            "expires_at": expiry_text,
            "statusText": "批次已准备",
        }

    def start(self, *, session_token: str, batch_token: str) -> Mapping[str, Any]:
        return self._start_for_identity(self._identity(session_token), batch_token)

    def _start_for_identity(self, identity: Mapping[str, str], batch_token: str) -> Mapping[str, Any]:
        batch = self._owned_batch_for_identity(identity, batch_token)
        with batch.condition:
            self._raise_if_unavailable(batch)
            if not batch.started:
                try:
                    actor = DailySelectionActor(
                        actor_id=identity["actor_id"], workspace_id=identity["workspace_id"]
                    )
                    config = _platform_config(
                        self._dependencies.provider_config_resolver(actor), batch.platform
                    )
                    if not isinstance(config, Mapping):
                        raise ValueError("provider configuration is unavailable")
                    provider = self._dependencies.provider_factory(config)
                    batch.provider = provider
                    batch.started = True
                    if self._repository is not None:
                        self._repository.set_status(batch.batch_id, "running")
                except Exception:
                    batch.provider = None
                    self._set_fatal(batch, "start_failed", "采集服务启动失败")
                    raise _BatchFatal(batch.fatal_code, batch.fatal_message) from None
            return {"ok": True, "batch_token": batch.token, "statusText": "批次已启动"}

    def item(self, *, session_token: str, batch_token: str, source_url: str) -> Mapping[str, Any]:
        return self._item_for_identity(self._identity(session_token), batch_token, source_url)

    def _item_for_identity(self, identity: Mapping[str, str], batch_token: str, source_url: str) -> Mapping[str, Any]:
        batch = self._owned_batch_for_identity(identity, batch_token)
        canonical_url, offer_id = canonical_platform_url(batch.platform, source_url)
        with batch.condition:
            self._raise_if_unavailable(batch)
            if not batch.started:
                raise RuntimeError("capture batch has not been started")
            item = batch.items.get(offer_id)
            if item is None or item.source_url != canonical_url:
                raise LookupError("source_url is not pending in this capture batch")
            while item.status == "running":
                batch.condition.wait()
            if item.status in {"succeeded", "failed", "skipped"}:
                return _item_response(item)
            item.status = "running"
            batch.running_items += 1
            if self._repository is not None:
                self._repository.update_item(batch.batch_id, item.offer_id, status="running", increment_attempt=True)

        try:
            response = self._capture_item(batch, item)
        except _ItemCaptureDiagnostic as error:
            # Provider 失败保留安全的结构化诊断（上游错误码 + 中文原因），
            # 前端"采集明细"据此展示具体失败原因。
            with batch.condition:
                response = _failure(item, error.error_code, error.message)
        except Exception:
            # Provider detail errors remain per-item diagnostics.  Do not expose
            # arbitrary upstream text because it can contain request metadata.
            with batch.condition:
                response = _failure(item, "capture_failed", "商品详情采集失败")
        finally:
            with batch.condition:
                if item.status == "running":
                    item.status = "failed"
                    item.error_code = "capture_failed"
                    item.message = "商品详情采集失败"
                batch.running_items -= 1
                batch.condition.notify_all()
            self._persist_item(batch, item)
        return response

    def finish(self, *, session_token: str, batch_token: str, cancelled: bool) -> Mapping[str, Any]:
        """Finalize a batch without performing media I/O on the caller thread."""
        summary, _materialize = self.finish_deferred(
            session_token=session_token, batch_token=batch_token, cancelled=cancelled
        )
        return summary

    def finish_deferred(
        self, *, session_token: str, batch_token: str, cancelled: bool
    ) -> tuple[Mapping[str, Any], bool]:
        """Return the authoritative summary and the one-time materialization claim."""
        return self._finish_for_identity(self._identity(session_token), batch_token, cancelled)

    def _finish_for_identity(
        self, identity: Mapping[str, str], batch_token: str, cancelled: bool
    ) -> tuple[Mapping[str, Any], bool]:
        completed = self._completed_summary(identity, batch_token)
        if completed is not None:
            return completed, False
        batch = self._owned_batch_for_identity(identity, batch_token)
        return self._finalize_batch(batch, cancelled=cancelled, retain_summary=True)

    def materialize(self, workspace_id: str) -> Any:
        return self._dependencies.draft_writer.media_assets.materialize_until_idle(
            workspace_id=workspace_id
        )

    def materialize_best_effort(self, workspace_id: str) -> None:
        try:
            self.materialize(workspace_id)
        except Exception:
            # Media materialization is retryable V2 follow-up work; its failure
            # must never rewrite the already-authoritative capture summary.
            return None

    def prepare_persistent_start(
        self, *, actor_id: str, workspace_id: str, batch_id: str
    ) -> Mapping[str, Any]:
        """Claim one prepared persistent batch for workbench-owned execution."""
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        from .shop_parsing import detect_shop_platform

        persistent = self._repository.get(workspace_id=workspace_id, batch_id=batch_id)
        if persistent is None:
            raise LookupError("capture batch not found")
        if str(persistent.get("status") or "") != "prepared":
            raise ValueError("only a prepared capture batch can be started")
        persisted_items = self._repository.items(
            workspace_id=workspace_id, batch_id=batch_id, limit=_MAX_URLS_PER_BATCH, offset=0
        )
        restored = False
        with self._lock:
            batch = next(
                (
                    candidate
                    for candidate in self._batches.values()
                    if candidate.batch_id == batch_id
                    and candidate.actor_id == actor_id
                    and candidate.workspace_id == workspace_id
                    and not candidate.finished
                ),
                None,
            )
            if batch is None:
                token = secrets.token_urlsafe(24)
                now = self._clock()
                expiry_text = (datetime.now(timezone.utc) + timedelta(seconds=self._ttl_seconds)).isoformat()
                pending = {
                    str(item["offer_id"]): _Item(
                        offer_id=str(item["offer_id"]),
                        source_url=str(item["source_url"]),
                        source_title=str(item.get("source_title") or ""),
                    )
                    for item in persisted_items
                    if str(item.get("status") or "pending") in {"pending", "unprocessed"}
                }
                batch = _Batch(
                    token=token,
                    batch_id=batch_id,
                    actor_id=actor_id,
                    workspace_id=workspace_id,
                    page_url=str(persistent.get("page_url") or ""),
                    platform=(
                        detect_shop_platform(str(persisted_items[0].get("source_url") or ""))
                        if persisted_items
                        else "1688"
                    ),
                    expires_at=now + self._ttl_seconds,
                    expires_at_text=expiry_text,
                    items=pending,
                    existing_offer_ids=tuple(
                        str(item["offer_id"])
                        for item in persisted_items
                        if str(item.get("status") or "") == "skipped"
                    ),
                    include_existing=bool(persistent.get("include_existing")),
                )
                self._batches[token] = batch
                restored = True
        if restored:
            timer = self._start_timer(self._ttl_seconds, lambda: self._expire_batch(batch.token))
            with self._lock:
                if self._batches.get(batch.token) is batch:
                    batch.expiry_timer = timer
                elif hasattr(timer, "cancel"):
                    timer.cancel()
        with batch.condition:
            if batch.execution_claimed:
                raise ValueError("capture batch is already queued")
            if batch.closing or batch.finished:
                raise ValueError("capture batch is already finished")
            batch.execution_claimed = True
        self._repository.set_status(batch.batch_id, "queued")
        return {
            "batch": self._repository.get(workspace_id=workspace_id, batch_id=batch_id),
            "batch_token": batch.token,
            "execute": True,
        }

    def execute_persistent_batch(
        self, *, actor_id: str, workspace_id: str, batch_token: str
    ) -> None:
        """Run a workbench-started batch; a provider-start failure stays retryable."""
        identity = {"actor_id": actor_id, "workspace_id": workspace_id}
        try:
            self._start_for_identity(identity, batch_token)
        except Exception:
            try:
                batch = self._owned_batch_for_identity(identity, batch_token)
            except Exception:
                return
            with batch.condition:
                batch.provider = None
                batch.started = False
                batch.execution_claimed = False
                batch.fatal_code = ""
                batch.fatal_message = ""
                batch.condition.notify_all()
            if self._repository is not None:
                self._repository.set_status(
                    batch.batch_id,
                    "prepared",
                    error_code="start_failed",
                    error_message="万邦临时凭据申请失败，请稍后重新启动",
                )
            return

        try:
            self._execute_pending_items(identity, batch_token)
        except Exception:
            try:
                batch = self._owned_batch_for_identity(identity, batch_token)
                with batch.condition:
                    self._set_fatal(batch, "execution_failed", "万邦批次执行失败")
            except Exception:
                return
        finally:
            try:
                _summary, materialize = self._finish_for_identity(identity, batch_token, False)
                if materialize:
                    self.materialize_best_effort(workspace_id)
            except Exception:
                return

    def prepare_retry_child(self, *, actor_id: str, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        """Synchronously validate and create a child; never call the provider here."""
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        with self._lock:
            parent = self._repository.get(workspace_id=workspace_id, batch_id=batch_id)
            if parent is None:
                raise LookupError("capture batch not found")
            if str(parent.get("status") or "") not in {"completed", "partial", "cancelled", "failed", "expired"}:
                raise ValueError("capture batch must be finished before retry")
            existing = self._repository.retry_child(workspace_id=workspace_id, parent_batch_id=batch_id)
            if existing is not None:
                child_status = str(existing.get("status") or "")
                if child_status in {"completed", "partial"}:
                    return {"batch": existing, "batch_token": "", "execute": False}
                if child_status in {"prepared", "queued", "running"}:
                    token = next(
                        (
                            candidate_token
                            for candidate_token, candidate_batch in self._batches.items()
                            if candidate_batch.batch_id == existing["batch_id"]
                            and candidate_batch.actor_id == actor_id
                            and candidate_batch.workspace_id == workspace_id
                        ),
                        "",
                    )
                    if token:
                        return {"batch": existing, "batch_token": token, "execute": False}
                    raise ValueError("retry child is still active; wait for expiry before retrying")
            urls = self._repository.failed_urls(workspace_id=workspace_id, batch_id=batch_id)
            if not urls:
                raise ValueError("capture batch has no failed URLs")
            identity = {"actor_id": actor_id, "workspace_id": workspace_id}
            child = self._prepare_for_identity(
                identity, page_url=urls[0], source_urls=list(urls), parent_batch_id=batch_id
            )
            token = str(child["batch_token"])
            return {
                "batch": self._repository.get(workspace_id=workspace_id, batch_id=str(child["batch_id"])),
                "batch_token": token,
                "execute": True,
            }

    def execute_retry_child(self, *, actor_id: str, workspace_id: str, batch_token: str) -> None:
        identity = {"actor_id": actor_id, "workspace_id": workspace_id}
        try:
            self._start_for_identity(identity, batch_token)
            self._execute_pending_items(identity, batch_token)
        except Exception:
            try:
                batch = self._owned_batch_for_identity(identity, batch_token)
                with batch.condition:
                    self._set_fatal(batch, "retry_execution_failed", "服务器重试执行失败")
            except Exception:
                return
        finally:
            try:
                _summary, materialize = self._finish_for_identity(identity, batch_token, False)
                if materialize:
                    self.materialize_best_effort(workspace_id)
            except Exception:
                return

    def retry_failed(self, *, actor_id: str, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        """Compatibility helper for callers that explicitly need synchronous execution."""
        child = self.prepare_retry_child(actor_id=actor_id, workspace_id=workspace_id, batch_id=batch_id)
        token = str(child.pop("batch_token"))
        if child.pop("execute", False):
            self.execute_retry_child(actor_id=actor_id, workspace_id=workspace_id, batch_token=token)
        return child

    def sku_repull_state(self, *, actor_id: str, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        if self._repository is None:
            return _empty_sku_repull_state()
        self._require_persistent_batch(workspace_id, batch_id)
        with self._sku_repull_lock:
            job = self._sku_repull_jobs.get(batch_id)
            if job is not None:
                return job.to_state()
        stored = self._repository.get_batch_sku_repull_state(batch_id)
        if not stored.get("status"):
            return _empty_sku_repull_state()
        return stored

    def start_sku_repull(self, *, actor_id: str, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        batch = self._require_persistent_batch(workspace_id, batch_id)
        if str(batch.get("status") or "") not in {"completed", "partial"}:
            raise ValueError("only completed or partial capture batches can backfill SKU")
        targets = self._sku_incomplete_candidates(batch_id)
        with self._sku_repull_lock:
            existing = self._sku_repull_jobs.get(batch_id)
            if existing is not None and existing.status == "running":
                return existing.to_state()
            if not targets:
                state = {
                    "status": "completed", "round": 1, "total": 0, "done": 0,
                    "succeeded": 0, "failed": 0, "message": "本批次没有需要补齐 SKU 的候选",
                    "updated_at": _now_text(),
                }
                self._repository.set_batch_sku_repull_state(batch_id, state)
                return state
            job = _SkuRepullJob(
                batch_id=batch_id, actor_id=actor_id, workspace_id=workspace_id,
                round=1, total=len(targets), message="第 1 轮补齐进行中", updated_at=_now_text(),
            )
            self._sku_repull_jobs[batch_id] = job
        threading.Thread(
            target=self._run_sku_repull, args=(actor_id, workspace_id, batch_id, list(targets)),
            name=f"plugin-sku-repull-{batch_id[:8]}", daemon=True,
        ).start()
        return job.to_state()

    def cancel_sku_repull(self, *, actor_id: str, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        self._require_persistent_batch(workspace_id, batch_id)
        with self._sku_repull_lock:
            job = self._sku_repull_jobs.get(batch_id)
            if job is not None and job.status == "running":
                job.cancel_event.set()
        return self.sku_repull_state(actor_id=actor_id, workspace_id=workspace_id, batch_id=batch_id)

    def confirm_candidates(
        self, *, actor_id: str, workspace_id: str, batch_id: str, offer_ids: Sequence[str]
    ) -> Mapping[str, Any]:
        """Confirm selected pending candidates into the draft pool, idempotently."""
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        batch = self._require_persistent_batch(workspace_id, batch_id)
        include_existing = bool(batch.get("include_existing"))
        with self._sku_repull_lock:
            job = self._sku_repull_jobs.get(batch_id)
            if job is not None and job.status == "running":
                raise ValueError("SKU backfill is running; confirm after it completes")
        selected = [str(offer_id).strip() for offer_id in offer_ids if str(offer_id).strip()]
        if not selected:
            raise ValueError("at least one candidate offer is required")
        confirmed: list[Mapping[str, Any]] = []
        for offer_id in selected:
            item = self._repository_item(batch_id, offer_id)
            if item is None or str(item.get("review_status") or "") != "pending":
                continue
            candidate = _candidate_from_json(item.get("candidate_json"))
            if candidate is None:
                continue
            intake = self._dependencies.draft_writer.intake_shop_candidate(
                batch_id=batch_id,
                workspace_id=workspace_id,
                candidate=candidate,
                collection_channel="plugin_capture",
                allow_existing=include_existing,
            )
            action = str(intake.get("action") or "created")
            draft = intake.get("draft")
            draft_id = int(draft["id"]) if isinstance(draft, Mapping) and draft.get("id") is not None else None
            self._repository.set_item_review_status(
                batch_id, offer_id, review_status="confirmed", draft_id=draft_id,
                outcome="created" if action == "created" else ("refreshed" if action == "refreshed" else "skipped"),
            )
            confirmed.append({
                "offer_id": offer_id, "action": action, "draft_id": draft_id,
            })
        return {"ok": True, "confirmed": confirmed, "confirmed_count": len(confirmed)}

    def list_candidates(
        self, *, actor_id: str, workspace_id: str, batch_id: str
    ) -> Mapping[str, Any]:
        """Return captured candidates for review, with review and SKU metadata."""
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        self._require_persistent_batch(workspace_id, batch_id)
        items = self._repository.candidate_items(batch_id)
        views = [_candidate_view(item) for item in items]
        return {"items": views, "total": len(views)}

    def list_skipped(
        self, *, actor_id: str, workspace_id: str, batch_id: str
    ) -> Mapping[str, Any]:
        """Return items skipped during capture (敏感词命中 / 超过重量上限等)，附原因。"""
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        self._require_persistent_batch(workspace_id, batch_id)
        items = self._repository.skipped_items(batch_id)
        views = [_skipped_item_view(item) for item in items]
        counts: dict[str, int] = {}
        for item in views:
            counts[item["error_code"] or "skipped"] = counts.get(item["error_code"] or "skipped", 0) + 1
        return {"items": views, "total": len(views), "reason_counts": counts}

    def _require_persistent_batch(self, workspace_id: str, batch_id: str) -> Mapping[str, Any]:
        if self._repository is None:
            raise LookupError("persistent capture storage is unavailable")
        batch = self._repository.get(workspace_id=workspace_id, batch_id=batch_id)
        if batch is None:
            raise LookupError("capture batch not found")
        return batch

    def _repository_item(self, batch_id: str, offer_id: str) -> Mapping[str, Any] | None:
        if self._repository is None:
            return None
        return self._repository.get_item(batch_id, offer_id)

    def _sku_incomplete_candidates(self, batch_id: str) -> tuple[Mapping[str, Any], ...]:
        return tuple(
            item for item in self._repository.pending_review_items(batch_id)
            if _candidate_sku_empty(_candidate_from_json(item.get("candidate_json")))
        )

    def _run_sku_repull(
        self, actor_id: str, workspace_id: str, batch_id: str, targets: list[Mapping[str, Any]]
    ) -> None:
        with self._sku_repull_lock:
            job = self._sku_repull_jobs.get(batch_id)
        if job is None:
            return
        try:
            actor = DailySelectionActor(actor_id=actor_id, workspace_id=workspace_id)
            first = _candidate_from_json(str(targets[0].get("candidate_json") or "")) if targets else None
            platform = str((first or {}).get("source_platform") or "1688")
            config = _platform_config(self._dependencies.provider_config_resolver(actor), platform)
            provider = self._dependencies.provider_factory(config)
        except Exception:
            job.status = "failed"
            job.message = "采集服务未配置，无法补齐 SKU"
            job.updated_at = _now_text()
            self._persist_sku_repull(job)
            return
        from .normalizer import enrich_candidate_with_detail
        from .contracts import DailySelectionCandidate as Candidate

        def repull_one(item: Mapping[str, Any]) -> None:
            if job.cancel_event.is_set():
                return
            candidate = _candidate_from_json(item.get("candidate_json"))
            if candidate is None:
                with job.progress_lock:
                    job.failed += 1
                return
            try:
                model = Candidate.model_validate(candidate)
                result = provider.get_item_detail(model.offer_id)
                if bool(getattr(result, "ok", False)):
                    enriched = enrich_candidate_with_detail(
                        model, getattr(result, "response"), evidence=getattr(result, "audit", None)
                    )
                    enriched_data = enriched.model_dump(mode="python")
                    enriched_data["candidate_id"] = (
                        f"{model.source_platform}:{model.offer_id}"
                    )
                    self._repository.update_item_candidate(
                        batch_id, str(item.get("offer_id")), candidate=enriched_data, review_status="pending"
                    )
                    with job.progress_lock:
                        job.succeeded += 1
                else:
                    with job.progress_lock:
                        job.failed += 1
            except Exception:
                with job.progress_lock:
                    job.failed += 1
            finally:
                with job.progress_lock:
                    job.done += 1
                    job.updated_at = _now_text()

        with ThreadPoolExecutor(max_workers=min(3, max(1, len(targets))), thread_name_prefix="plugin-sku-repull") as executor:
            futures = [executor.submit(repull_one, item) for item in targets]
            for future in futures:
                if job.cancel_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    break
                future.result()
        if job.status == "running" and job.cancel_event.is_set():
            job.status = "cancelled"
            job.message = f"第 {job.round} 轮已中断：完成 {job.done}/{job.total}"
        elif job.status == "running":
            job.status = "completed"
            job.message = f"第 {job.round} 轮补齐完成：成功 {job.succeeded}，失败 {job.failed}"
        job.updated_at = _now_text()
        self._persist_sku_repull(job)

    def _persist_sku_repull(self, job: _SkuRepullJob) -> None:
        if self._repository is not None:
            try:
                self._repository.set_batch_sku_repull_state(job.batch_id, job.to_state())
            except Exception:
                pass

    def _maybe_auto_sku_repull(self, batch: _Batch, persistent_status: str) -> None:
        """Start the first SKU backfill round once a batch settles as a candidate set."""
        if persistent_status not in {"completed", "partial"}:
            return
        try:
            self.start_sku_repull(
                actor_id=batch.actor_id,
                workspace_id=batch.workspace_id,
                batch_id=batch.batch_id,
            )
        except Exception:
            # Automatic backfill is best-effort; the user can still trigger it manually.
            return

    def _execute_pending_items(
        self, identity: Mapping[str, str], batch_token: str
    ) -> None:
        """Dispatch with three workers while the module semaphore caps all batches."""
        batch = self._owned_batch_for_identity(identity, batch_token)
        iterator = iter(tuple(batch.items.values()))
        iterator_lock = threading.Lock()
        stop = threading.Event()

        def worker() -> None:
            while not stop.is_set():
                with iterator_lock:
                    try:
                        item = next(iterator)
                    except StopIteration:
                        return
                try:
                    self._item_for_identity(identity, batch_token, item.source_url)
                except _BatchFatal:
                    stop.set()
                    return

        worker_count = min(_MAX_DETAIL_CONCURRENCY, len(batch.items))
        if worker_count <= 0:
            return
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="onebound-item") as executor:
            futures = [executor.submit(worker) for _ in range(worker_count)]
            for future in futures:
                future.result()


    def _capture_item(self, batch: _Batch, item: _Item) -> Mapping[str, Any]:
        if batch.provider is None:
            raise RuntimeError("capture batch provider is unavailable")
        provider = batch.provider
        with _DETAIL_CALL_SEMAPHORE:
            result = provider.get_item_detail(item.offer_id)
        if not bool(getattr(result, "ok", False)):
            raise _ItemCaptureDiagnostic(
                _provider_failure_code(result),
                _provider_failure_message(result),
            )
        candidate = normalize_detail_response(
            getattr(result, "response"),
            evidence=getattr(result, "audit", None),
            platform=batch.platform,
        ).model_dump(mode="python")
        if str(candidate.get("offer_id", "")) != item.offer_id:
            raise ValueError("provider returned a mismatched offer")
        candidate["candidate_id"] = f"{batch.platform}:{item.offer_id}"
        item.source_title = _candidate_source_title(candidate)
        item.price_cny = _number_or_none(candidate.get("price_cny"))
        item.shop_name = str(candidate.get("shop_name") or "")
        matched_word = candidate_matches_sensitive_word(
            candidate, read_sensitive_words(self._dependencies.database_path)
        )
        if matched_word:
            # 命中用户敏感词库：跳过为候选，不进入确认入池与草稿池。
            item.status = "skipped"
            item.outcome = "skipped"
            item.candidate = None
            item.review_status = ""
            item.error_code = "sensitive_word"
            item.message = f"命中敏感词「{matched_word}」，已跳过"
            return _item_response(item)
        weight_message = weight_limit_message(
            candidate, active_weight_limit(self._dependencies.database_path)
        )
        if weight_message:
            # 已采集重量超过用户设置的上限：跳过为候选；无准确重量的商品不受影响。
            item.status = "skipped"
            item.outcome = "skipped"
            item.candidate = None
            item.review_status = ""
            item.error_code = "weight_limit"
            item.message = weight_message
            return _item_response(item)
        # 采集成功仅登记为候选，不直接写入草稿池；确认入池由用户在插件页手动完成。
        item.status = "succeeded"
        item.outcome = ""
        item.candidate = candidate
        item.review_status = "pending"
        item.message = "商品已采集为候选"
        if self._repository is not None:
            self._repository.update_item_candidate(
                batch.batch_id, item.offer_id, candidate=candidate, review_status="pending"
            )
        return _item_response(item)

    def _identity(self, session_token: str) -> Mapping[str, str]:
        if not isinstance(session_token, str) or not session_token.strip():
            raise PermissionError("session_token is required")
        return self._dependencies.plugin_queue.identity_for_session(session_token)

    def _owned_batch(self, session_token: str, batch_token: str) -> tuple[_Batch, Mapping[str, str]]:
        identity = self._identity(session_token)
        return self._owned_batch_for_identity(identity, batch_token), identity

    def _owned_batch_for_identity(self, identity: Mapping[str, str], batch_token: str) -> _Batch:
        if not isinstance(batch_token, str) or not batch_token.strip():
            raise ValueError("batch_token is required")
        with self._lock:
            batch = self._batches.get(batch_token)
        if batch is None or batch.actor_id != identity["actor_id"] or batch.workspace_id != identity["workspace_id"]:
            raise LookupError("capture batch not found")
        return batch

    def _raise_if_unavailable(self, batch: _Batch) -> None:
        if batch.fatal_code:
            raise _BatchFatal(batch.fatal_code, batch.fatal_message)
        if batch.closing or batch.finished:
            raise _BatchClosed("capture batch is closing or finished")

    def _set_fatal(self, batch: _Batch, code: str, message: str) -> None:
        batch.fatal_code = code
        batch.fatal_message = message

    def _finalize_batch(
        self, batch: _Batch, *, cancelled: bool, retain_summary: bool
    ) -> tuple[Mapping[str, Any], bool]:
        with batch.condition:
            if batch.final_summary is not None:
                return batch.final_summary, False
            if batch.closing:
                while batch.final_summary is None:
                    batch.condition.wait()
                return batch.final_summary, False
            batch.closing = True
            while batch.running_items:
                batch.condition.wait()
            for item in batch.items.values():
                if item.status in {"pending", "running"}:
                    item.status = "unprocessed"
                    item.outcome = "unprocessed"
                    item.message = "批次已结束，未执行"
            batch.final_summary = _finish_summary(batch, cancelled=cancelled)
            batch.finished = True
            batch.provider = None
            materialize = not batch.materialization_claimed
            batch.materialization_claimed = True
            batch.condition.notify_all()
        if self._repository is not None:
            for item in batch.items.values():
                self._persist_item(batch, item)
            persistent_status = "expired"
            if retain_summary:
                if cancelled:
                    persistent_status = "cancelled"
                elif batch.fatal_code:
                    persistent_status = "failed"
                elif batch.final_summary.get("failed_count") or batch.final_summary.get("unprocessed_count"):
                    persistent_status = "partial"
                else:
                    persistent_status = "completed"
            self._repository.set_status(
                batch.batch_id,
                persistent_status,
                cancelled=cancelled,
                error_code=batch.fatal_code,
                error_message=batch.fatal_message,
                summary=batch.final_summary,
            )
            if persistent_status in {"completed", "partial"}:
                self._maybe_auto_sku_repull(batch, persistent_status)
        self._cancel_timer(batch)
        completed: _CompletedBatch | None = None
        with self._lock:
            if self._batches.get(batch.token) is batch:
                self._batches.pop(batch.token, None)
            if retain_summary:
                completed = _CompletedBatch(
                    actor_id=batch.actor_id,
                    workspace_id=batch.workspace_id,
                    summary=batch.final_summary,
                )
                self._completed[batch.token] = completed
        if completed is not None:
            completed.cleanup_timer = self._start_timer(
                self._ttl_seconds, lambda: self._discard_completed(batch.token)
            )
        return batch.final_summary, materialize

    def _expire_batch(self, batch_token: str) -> None:
        with self._lock:
            batch = self._batches.get(batch_token)
        if batch is None:
            return
        _summary, materialize = self._finalize_batch(
            batch, cancelled=True, retain_summary=False
        )
        if materialize:
            self.materialize_best_effort(batch.workspace_id)

    def _completed_summary(
        self, identity: Mapping[str, str], batch_token: str
    ) -> Mapping[str, Any] | None:
        with self._lock:
            completed = self._completed.get(batch_token)
        if completed is None:
            return None
        if (
            completed.actor_id != identity["actor_id"]
            or completed.workspace_id != identity["workspace_id"]
        ):
            raise LookupError("capture batch not found")
        return completed.summary

    def _discard_completed(self, batch_token: str) -> None:
        with self._lock:
            self._completed.pop(batch_token, None)

    def _persist_item(self, batch: _Batch, item: _Item) -> None:
        if self._repository is not None:
            self._repository.update_item(
                batch.batch_id, item.offer_id, status=item.status, outcome=item.outcome,
                draft_id=item.draft_id, source_title=item.source_title, error_code=item.error_code,
                error_message=item.message,
            )

    def _start_timer(self, delay: float, callback: Callable[[], None]) -> Any:
        timer = self._timer_factory(delay, callback) if self._timer_factory else threading.Timer(delay, callback)
        if hasattr(timer, "daemon"):
            timer.daemon = True
        timer.start()
        return timer

    @staticmethod
    def _cancel_timer(batch: _Batch) -> None:
        timer = batch.expiry_timer
        if timer is not None and hasattr(timer, "cancel"):
            timer.cancel()
        batch.expiry_timer = None


class _BatchFatal(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ItemCaptureDiagnostic(RuntimeError):
    """Carries a safe, user-readable per-item capture failure diagnosis."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


def _provider_failure_code(result: Any) -> str:
    """Derive a stable error code from a failed ProviderCallResult."""
    response = getattr(result, "response", None)
    if isinstance(response, Mapping):
        upstream = str(response.get("error", "") or "").strip()
        if upstream in _UPSTREAM_ERROR_REASONS:
            return upstream
    error = getattr(result, "error", None)
    code = str(getattr(error, "code", "") or "").strip()
    if code and _UPSTREAM_ERROR_CODE_RE.fullmatch(code):
        return code
    return "capture_failed"


def _provider_failure_message(result: Any) -> str:
    """Build a safe Chinese diagnosis from structured error fields only.

    Never surfaces raw upstream body text: the provider's sanitized response may
    still contain arbitrary platform text. Only bounded error codes are mapped.
    """
    response = getattr(result, "response", None)
    upstream = ""
    if isinstance(response, Mapping):
        candidate = str(response.get("error", "") or "").strip()
        if candidate and _UPSTREAM_ERROR_CODE_RE.fullmatch(candidate):
            upstream = candidate
    error = getattr(result, "error", None)
    provider_code = str(getattr(error, "code", "") or "").strip()
    if upstream in _UPSTREAM_ERROR_REASONS:
        return f"{_UPSTREAM_ERROR_REASONS[upstream]}（code: {upstream}）"
    if provider_code in _PROVIDER_ERROR_REASONS and provider_code != "upstream_failed":
        return _PROVIDER_ERROR_REASONS[provider_code]
    # 上游真实业务错误码（error_code）优先于笼统的 upstream_failed 兜底文案。
    context = getattr(error, "context", None)
    context = context if isinstance(context, Mapping) else {}
    upstream_code = str(context.get("upstream_code") or "").strip()
    if upstream_code and upstream_code not in {"0000", "0"}:
        if upstream_code in _ONE_BOUND_ERROR_REASONS:
            return f"{_ONE_BOUND_ERROR_REASONS[upstream_code]}（error_code: {upstream_code}）"
        upstream_reason = str(context.get("upstream_reason") or "").strip()
        suffix = f"，{upstream_reason[:60]}" if upstream_reason else ""
        return f"万邦未返回该商品数据（error_code: {upstream_code}{suffix}）"
    if provider_code in _PROVIDER_ERROR_REASONS:
        return _PROVIDER_ERROR_REASONS[provider_code]
    if upstream:
        return f"万邦未返回该商品数据（code: {upstream}）"
    return "商品详情采集失败"


class _BatchClosed(RuntimeError):
    pass


def register_plugin_onebound_capture_routes(
    router: APIRouter, dependencies: PluginOneBoundCaptureDependencies
) -> PluginOneBoundCaptureService:
    """Register the four browser capture endpoints without expanding legacy APIs."""
    service = PluginOneBoundCaptureService(dependencies)

    @router.post("/plugin/product-capture/onebound-batches/prepare")
    def prepare(payload: Mapping[str, Any] = Body(...)) -> Mapping[str, Any]:
        try:
            source_urls = payload.get("source_urls", payload.get("links"))
            return service.prepare(
                session_token=_required_text(payload.get("session_token"), "session_token"),
                page_url=_required_text(payload.get("page_url"), "page_url"),
                source_urls=list(source_urls) if isinstance(source_urls, list) else source_urls,
                include_existing=bool(payload.get("include_existing")),
            )
        except PermissionError as error:
            raise HTTPException(status_code=401, detail="invalid plugin session") from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.post("/plugin/product-capture/onebound-batches/start")
    def start(payload: Mapping[str, Any] = Body(...)) -> Mapping[str, Any]:
        try:
            return service.start(
                session_token=_required_text(payload.get("session_token"), "session_token"),
                batch_token=_required_text(payload.get("batch_token", payload.get("batch_id")), "batch_token"),
            )
        except PermissionError as error:
            raise HTTPException(status_code=401, detail="invalid plugin session") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except _BatchFatal as error:
            raise HTTPException(status_code=503, detail=error.code) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail="unable to start capture batch") from error

    @router.post("/plugin/product-capture/onebound-batches/item")
    def item(payload: Mapping[str, Any] = Body(...)) -> Mapping[str, Any]:
        try:
            return service.item(
                session_token=_required_text(payload.get("session_token"), "session_token"),
                batch_token=_required_text(payload.get("batch_token", payload.get("batch_id")), "batch_token"),
                source_url=_required_text(payload.get("source_url"), "source_url"),
            )
        except PermissionError as error:
            raise HTTPException(status_code=401, detail="invalid plugin session") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except _BatchFatal as error:
            raise HTTPException(status_code=503, detail=error.code) from error
        except _BatchClosed as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.post("/plugin/product-capture/onebound-batches/finish")
    def finish(
        background_tasks: BackgroundTasks,
        payload: Mapping[str, Any] = Body(...),
    ) -> Mapping[str, Any]:
        try:
            session_token = _required_text(payload.get("session_token"), "session_token")
            summary, materialize = service.finish_deferred(
                session_token=session_token,
                batch_token=_required_text(payload.get("batch_token", payload.get("batch_id")), "batch_token"),
                cancelled=bool(payload.get("cancelled", False)),
            )
            if materialize:
                workspace_id = service._identity(session_token)["workspace_id"]
                background_tasks.add_task(service.materialize_best_effort, workspace_id)
            return summary
        except PermissionError as error:
            raise HTTPException(status_code=401, detail="invalid plugin session") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    if dependencies.resolve_actor is not None and service._repository is not None:
        prefix = "/desktop/data-collection/plugin-onebound-batches"

        def desktop_actor(value: Any = Depends(dependencies.resolve_actor)) -> DailySelectionActor:
            try:
                return DailySelectionActor.model_validate(value)
            except (ValidationError, TypeError, ValueError) as error:
                actor_id = getattr(value, "actor_id", None) or getattr(value, "id", None)
                workspace_id = getattr(value, "workspace_id", None)
                if isinstance(actor_id, str) and actor_id.strip() and isinstance(workspace_id, str) and workspace_id.strip():
                    return DailySelectionActor(actor_id=actor_id, workspace_id=workspace_id)
                raise HTTPException(status_code=401, detail="authenticated workspace required") from error

        @router.get(prefix)
        def list_persistent_batches(
            limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0),
            actor: DailySelectionActor = Depends(desktop_actor),
        ) -> Mapping[str, Any]:
            items = service._repository.list(workspace_id=actor.workspace_id, limit=limit, offset=offset)
            return {"items": items, "total": service._repository.count(workspace_id=actor.workspace_id), "limit": limit, "offset": offset}

        @router.get(prefix + "/{batch_id}")
        def get_persistent_batch(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            batch = service._repository.get(workspace_id=actor.workspace_id, batch_id=batch_id)
            if batch is None:
                raise HTTPException(status_code=404, detail="capture batch not found")
            return {"batch": batch}

        @router.get(prefix + "/{batch_id}/items")
        def get_persistent_items(
            batch_id: str, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
            actor: DailySelectionActor = Depends(desktop_actor),
        ) -> Mapping[str, Any]:
            batch = service._repository.get(workspace_id=actor.workspace_id, batch_id=batch_id)
            if batch is None:
                raise HTTPException(status_code=404, detail="capture batch not found")
            items = service._repository.items(workspace_id=actor.workspace_id, batch_id=batch_id, limit=limit, offset=offset)
            return {"items": [_persisted_item_view(item) for item in items], "total": service._repository.count_items(workspace_id=actor.workspace_id, batch_id=batch_id), "limit": limit, "offset": offset}

        @router.post(prefix + "/{batch_id}/start", status_code=202)
        def start_persistent_batch(
            background_tasks: BackgroundTasks,
            batch_id: str,
            actor: DailySelectionActor = Depends(desktop_actor),
        ) -> Mapping[str, Any]:
            try:
                claimed = service.prepare_persistent_start(
                    actor_id=actor.actor_id,
                    workspace_id=actor.workspace_id,
                    batch_id=batch_id,
                )
                token = str(claimed.pop("batch_token"))
                if claimed.pop("execute", False):
                    background_tasks.add_task(
                        service.execute_persistent_batch,
                        actor_id=actor.actor_id,
                        workspace_id=actor.workspace_id,
                        batch_token=token,
                    )
                return claimed
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except (ValueError, RuntimeError) as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

        @router.post(prefix + "/{batch_id}/retry-failed", status_code=202)
        def retry_persistent_failed(background_tasks: BackgroundTasks, batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                child = service.prepare_retry_child(actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id)
                token = str(child.pop("batch_token"))
                if child.pop("execute", False):
                    background_tasks.add_task(service.execute_retry_child, actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_token=token)
                return child
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

        @router.get(prefix + "/{batch_id}/candidates")
        def list_persistent_candidates(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                return service.list_candidates(
                    actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        @router.get(prefix + "/{batch_id}/skipped")
        def list_persistent_skipped(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                return service.list_skipped(
                    actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        @router.get(prefix + "/{batch_id}/sku-repull/state")
        def get_plugin_sku_repull_state(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                return service.sku_repull_state(
                    actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        @router.post(prefix + "/{batch_id}/sku-repull/start")
        def start_plugin_sku_repull(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                return service.start_sku_repull(
                    actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

        @router.post(prefix + "/{batch_id}/sku-repull/cancel")
        def cancel_plugin_sku_repull(batch_id: str, actor: DailySelectionActor = Depends(desktop_actor)) -> Mapping[str, Any]:
            try:
                return service.cancel_sku_repull(
                    actor_id=actor.actor_id, workspace_id=actor.workspace_id, batch_id=batch_id,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        @router.post(prefix + "/{batch_id}/confirm")
        def confirm_plugin_candidates(
            batch_id: str,
            payload: Mapping[str, Any] = Body(...),
            actor: DailySelectionActor = Depends(desktop_actor),
        ) -> Mapping[str, Any]:
            try:
                offer_ids = payload.get("offer_ids", ())
                return service.confirm_candidates(
                    actor_id=actor.actor_id,
                    workspace_id=actor.workspace_id,
                    batch_id=batch_id,
                    offer_ids=list(offer_ids) if isinstance(offer_ids, (list, tuple)) else offer_ids,
                )
            except LookupError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

    return service


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _is_active_onebound_draft(draft: Mapping[str, Any] | None) -> bool:
    if not isinstance(draft, Mapping) or draft.get("status") == "deleted":
        return False
    return str(draft.get("source_type", "onebound_api")) == "onebound_api"


def _onebound_draft_by_candidate(
    repository: Any, candidate_id: str, workspace_id: str
) -> Mapping[str, Any] | None:
    """Query the exact OneBound row without breaking older lightweight fakes."""
    try:
        return repository.draft_by_candidate(
            candidate_id, workspace_id, source_type="onebound_api"
        )
    except TypeError:
        return repository.draft_by_candidate(candidate_id, workspace_id)


def _failure(item: _Item, error_code: str, message: str) -> Mapping[str, Any]:
    item.status = "failed"
    item.outcome = "failed"
    item.error_code = error_code
    item.message = message
    return _item_response(item)


def _candidate_source_title(candidate: Mapping[str, Any]) -> str:
    for key in ("source_title", "title", "product_name"):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat()


def _candidate_from_json(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _candidate_sku_empty(candidate: Mapping[str, Any] | None) -> bool:
    if not isinstance(candidate, Mapping):
        return True
    return not tuple(candidate.get("source_variant_records") or ())


def _empty_sku_repull_state() -> Mapping[str, Any]:
    return {
        "status": "idle",
        "round": 0,
        "total": 0,
        "done": 0,
        "succeeded": 0,
        "failed": 0,
        "message": "尚未补齐 SKU",
        "updated_at": "",
    }


def _candidate_view(item: Mapping[str, Any]) -> Mapping[str, Any]:
    candidate = _candidate_from_json(item.get("candidate_json"))
    variants = tuple((candidate or {}).get("source_variant_records") or ())
    return {
        "offer_id": str(item.get("offer_id") or ""),
        "source_url": str(item.get("source_url") or ""),
        "source_title": str(item.get("source_title") or ""),
        "review_status": str(item.get("review_status") or ""),
        "draft_id": item.get("draft_id"),
        "sku_count": len(variants),
        "main_image_url": str((candidate or {}).get("main_image_url") or ""),
        "price_cny": _number_or_none((candidate or {}).get("price_cny")),
        "shop_name": str((candidate or {}).get("shop_name") or ""),
    }


def _persisted_item_view(item: Mapping[str, Any]) -> Mapping[str, Any]:
    candidate = _candidate_from_json(item.get("candidate_json"))
    return {
        **item,
        "price_cny": _number_or_none((candidate or {}).get("price_cny")),
        "shop_name": str((candidate or {}).get("shop_name") or ""),
    }


def _skipped_item_view(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """被剔除商品的展示视图：标题兜底 offer_id，并保留 error_code/error_message 作为原因。"""
    source_title = str(item.get("source_title") or "").strip()
    return {
        "offer_id": str(item.get("offer_id") or ""),
        "source_url": str(item.get("source_url") or ""),
        "source_title": source_title or f"商品 {item.get('offer_id') or ''}",
        "error_code": str(item.get("error_code") or ""),
        "error_message": str(item.get("error_message") or ""),
        "updated_at": str(item.get("updated_at") or ""),
    }


def _item_response(item: _Item) -> Mapping[str, Any]:
    result: dict[str, Any] = {
        "ok": item.status != "failed",
        "outcome": item.outcome or item.status,
        "offer_id": item.offer_id,
        "source_url": item.source_url,
        "statusText": item.message or "等待采集",
    }
    if item.price_cny is not None:
        result["price_cny"] = item.price_cny
    if item.shop_name:
        result["shop_name"] = item.shop_name
    if item.draft_id is not None:
        result["draft_id"] = item.draft_id
    if item.error_code:
        result["error_code"] = item.error_code
        result["message"] = item.message
    return result


def _finish_summary(batch: _Batch, *, cancelled: bool) -> Mapping[str, Any]:
    items = tuple(batch.items.values())
    failed = tuple(item for item in items if item.status == "failed")
    return {
        "ok": True,
        "created_count": sum(item.outcome == "created" for item in items),
        "refreshed_count": sum(item.outcome == "refreshed" for item in items),
        "skipped_count": sum(item.status == "skipped" for item in items) + len(batch.existing_offer_ids),
        "failed_count": len(failed),
        "unprocessed_count": sum(item.status in {"pending", "running", "unprocessed"} for item in items),
        "failed_urls": [item.source_url for item in failed],
        "cancelled": cancelled,
        "statusText": "批次已完成" if not cancelled else "批次已取消",
    }


__all__ = [
    "PluginOneBoundCaptureDependencies",
    "PluginOneBoundCaptureService",
    "register_plugin_onebound_capture_routes",
]
