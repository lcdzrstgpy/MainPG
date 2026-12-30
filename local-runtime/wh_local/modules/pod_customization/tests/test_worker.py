from __future__ import annotations

import hashlib
import io
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from wh_local.modules.pod_customization.contracts import (
    BatchCreate,
    BusinessFields,
    DirectListingTrialCreate,
    ListingFields,
)
from wh_local.modules.pod_customization.billing_contract import (
    PodBillingAuthorizationRequired,
    PodCallOutcome,
    PodCallPlan,
    PodExecutionGrant,
)
from wh_local.modules.pod_customization.errors import PodExecutionExpired
from wh_local.modules.pod_customization.repository import PodRepositoryError
from wh_local.modules.pod_customization.service import PodCustomizationService
from wh_local.modules.pod_customization.worker import PodBillingRun
from wh_local.modules.product_processing.infrastructure.media import GeneratedMedia
from wh_local.session import Actor


def _encode(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def _pattern(index: int, *, text_error: bool = False) -> Image.Image:
    color = ((index * 47 + 40) % 220 + 20, (index * 71 + 60) % 210 + 20, (index * 29 + 90) % 200 + 30)
    image = Image.new("RGB", (96, 96), color)
    draw = ImageDraw.Draw(image)
    gap = 5 + index % 13
    for offset in range(-96, 192, gap):
        draw.line((offset, 0, offset - 96, 96), fill=(255 - color[0], 255 - color[1], 255 - color[2]), width=2)
    draw.ellipse((20 + index % 10, 20, 60, 60 + index % 7), outline="white", width=2)
    if text_error:
        draw.rectangle((0, 0, 12, 12), fill="black")
    return image


def _grid(patterns: list[Image.Image]) -> bytes:
    assert len(patterns) == 4
    image = Image.new("RGB", (192, 192), "white")
    for pattern, position in zip(patterns, ((0, 0), (96, 0), (0, 96), (96, 96)), strict=True):
        image.paste(pattern, position)
    return _encode(image)


class FakePodRuntime:
    def __init__(
        self,
        grids: list[bytes | Exception],
        *,
        optimized: bytes | None = None,
        publish_failures: dict[str, int] | None = None,
    ) -> None:
        self.grids = list(grids)
        self.optimized = optimized
        self.publish_failures = dict(publish_failures or {})
        self.requests = []
        self.optimization_requests = []
        self.publications: list[tuple[str, str]] = []
        self.executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="test-pod-ai")

    def submit(self, function, *args, **kwargs) -> Future:
        return self.executor.submit(function, *args, **kwargs)

    def generate_pattern_grid(self, request, *, grant=None, call_id="") -> bytes:
        self.requests.append(request)
        if not self.grids:
            raise RuntimeError("no fake grid remains")
        result = self.grids.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def generate_listing_grid(self, request, *, grant=None, call_id="") -> GeneratedMedia:
        assert grant is not None and grant.provider_key("wuyin")
        self.requests.append(request)
        if not self.grids:
            raise RuntimeError("no fake listing grid remains")
        result = self.grids.pop(0)
        if isinstance(result, Exception):
            raise result
        return GeneratedMedia(
            stage="grid_image",
            content=result,
            content_type="image/png",
            suffix=".png",
            provider="fake-listing",
            model=request.model_id,
            reference_count=1,
        )

    def split_listing_grid(self, media: GeneratedMedia) -> list[GeneratedMedia]:
        from wh_local.modules.pod_customization.images import split_grid_2x2

        return [
            GeneratedMedia(
                stage=f"grid_image_{index}",
                content=content,
                content_type="image/png",
                suffix=".png",
                provider=media.provider,
                model=media.model,
                reference_count=1,
            )
            for index, content in enumerate(split_grid_2x2(media.content), start=1)
        ]

    def publish_listing_image(self, media: GeneratedMedia, *, namespace: str, role: str) -> str:
        self.publications.append((namespace, role))
        remaining_failures = self.publish_failures.get(role, 0)
        if remaining_failures:
            self.publish_failures[role] = remaining_failures - 1
            raise RuntimeError(f"configured publication failure for {role}")
        digest = hashlib.sha256(media.content).hexdigest()[:12]
        return f"https://cos.example.com/{namespace}/{role}/{digest}.png"

    def optimize_scene(self, request, *, grant=None, call_id="") -> bytes:
        self.optimization_requests.append(request)
        if self.optimized is None:
            raise RuntimeError("scene optimization was not configured")
        return self.optimized

    def close(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)


class ListingOnlyRuntime(FakePodRuntime):
    def generate_pattern_grid(self, _request, *, grant=None, call_id="") -> bytes:
        raise AssertionError("style-grid v2 must use the reference-locked direct listing runtime")


class BlockingListingRuntime(ListingOnlyRuntime):
    def __init__(self, grids: list[bytes]) -> None:
        super().__init__(grids)
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="blocking-pod-ai")
        self.first_request_started = threading.Event()
        self.allow_first_request_to_finish = threading.Event()

    def generate_listing_grid(self, request, *, grant=None, call_id="") -> GeneratedMedia:
        assert grant is not None and grant.provider_key("wuyin")
        self.requests.append(request)
        if len(self.requests) == 1:
            self.first_request_started.set()
            assert self.allow_first_request_to_finish.wait(timeout=2)
        if not self.grids:
            raise RuntimeError("no fake listing grid remains")
        return GeneratedMedia(
            stage="grid_image",
            content=self.grids.pop(0),
            content_type="image/png",
            suffix=".png",
            provider="fake-listing",
            model=request.model_id,
            reference_count=1,
        )


class BeforeSubmitListingRuntime(ListingOnlyRuntime):
    def __init__(self, grids: list[bytes]) -> None:
        super().__init__(grids)
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="before-submit-pod-ai")
        self.before_provider_submit = threading.Event()
        self.allow_provider_submit = threading.Event()

    def generate_listing_grid(self, request, *, grant=None, call_id="", on_start=None) -> GeneratedMedia:
        assert on_start is not None
        self.before_provider_submit.set()
        assert self.allow_provider_submit.wait(timeout=2)
        on_start()
        self.requests.append(request)
        return GeneratedMedia(
            stage="grid_image",
            content=self.grids.pop(0),
            content_type="image/png",
            suffix=".png",
            provider="fake-listing",
            model=request.model_id,
            reference_count=1,
        )


def _actor() -> Actor:
    return Actor(id="designer-1", username="designer", role="admin", workspace_id="workspace-a")


class BillingCoordinator:
    def __init__(self) -> None:
        self.settlements = []
        self.freezes = []

    def freeze(self, _actor, plan):
        self.freezes.append(plan)
        # 服务端约定 freeze_id = idempotency_key，且全局唯一；用常量会让多次冻结撞唯一约束。
        return PodExecutionGrant(
            plan.idempotency_key,
            1,
            "2099-01-01T00:00:00Z",
            {"wuyin": "test-wuyin-key", "ark": "test-ark-key"},
        )

    def settle(self, _actor, _grant, plan, outcomes):
        self.settlements.append((plan, tuple(outcomes)))

    def regrant(self, actor, freeze_id):
        del actor
        return PodExecutionGrant(
            freeze_id,
            1,
            "2099-01-01T00:00:00Z",
            {"wuyin": "test-wuyin-key", "ark": "test-ark-key"},
        )


class FailingSettlementCoordinator(BillingCoordinator):
    def settle(self, _actor, _grant, _plan, _outcomes):
        raise OSError("billing network unavailable")


class RecoveringSettlementCoordinator(BillingCoordinator):
    def __init__(self) -> None:
        super().__init__()
        self.regrants: list[tuple[str, str, str]] = []

    def regrant(self, actor, freeze_id):
        self.regrants.append((actor.workspace_id, actor.id, freeze_id))
        return PodExecutionGrant(
            freeze_id,
            1,
            "2099-01-01T00:00:00Z",
            {"wuyin": "replacement-wuyin-key", "ark": "replacement-ark-key"},
        )


class ExpiringGrant:
    freeze_id = "freeze-expiring"
    rule_version = 1
    expires_at = "2099-01-01T00:00:00Z"

    def __init__(self) -> None:
        self.expired = False

    def provider_key(self, _provider: str) -> str:
        return "temporary-provider-key" if not self.expired else ""


class ExpiringRuntime(ListingOnlyRuntime):
    def generate_listing_grid(self, request, *, grant=None, call_id="") -> GeneratedMedia:
        media = super().generate_listing_grid(request, grant=grant, call_id=call_id)
        if len(self.requests) == 1:
            grant.expired = True
        return media


class ExpiringCoordinator(BillingCoordinator):
    def __init__(self, grant: ExpiringGrant) -> None:
        super().__init__()
        self.grant = grant

    def freeze(self, _actor, _plan):
        return self.grant

    def regrant(self, _actor, freeze_id):
        assert freeze_id == self.grant.freeze_id
        return PodExecutionGrant(
            freeze_id, 1, "2099-01-01T00:00:00Z", {"wuyin": "replacement-wuyin-key"}
        )


def _service(tmp_path: Path, runtime: FakePodRuntime, billing=None, *, title_runtime=None, start_workers: bool = True) -> PodCustomizationService:
    return PodCustomizationService(
        tmp_path / "workbench.sqlite3",
        tmp_path / "pod-assets",
        runtime,
        title_runtime=title_runtime,
        billing_coordinator=billing or BillingCoordinator(),
        start_workers=start_workers,
    )


def test_worker_without_in_memory_grant_marks_batch_failed(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = PodCustomizationService(
        tmp_path / "workbench.sqlite3",
        tmp_path / "pod-assets",
        runtime,
        start_workers=True,
    )
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    assert service.get_batch(actor, batch["id"])["status"] == "failed"
    assert runtime.requests == []
    service.close()
    runtime.close()


def test_settlement_network_failure_keeps_generation_result_retryable(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime, FailingSettlementCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "completed"
    pending = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
    assert pending[0]["status"] == "settlement_pending"
    assert "billing network unavailable" in pending[0]["error_message"]
    service.close()
    runtime.close()


def test_settle_stuck_billing_runs_releases_abandoned_pending_run(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime, FailingSettlementCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    service.worker.process_batch(batch["id"])

    pending = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
    assert pending and pending[0]["status"] == "settlement_pending"

    # v1 兼容期没有 settle_deadline，按冻结回执的 expires_at 判断是否到期，
    # 不自行加宽限：这里把冻结置为已过期，sweep 才会收口。
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_billing_runs SET grant_expires_at = '2000-01-01T00:00:00Z'"
        )

    # Swap in a working coordinator so the automatic sweep can settle and release.
    working = BillingCoordinator()
    service.billing_coordinator = working
    settled = service.settle_stuck_billing_runs()
    assert settled == 1
    assert service.repository.list_pending_billing_runs(actor.workspace_id, actor.id) == []
    assert working.settlements, "expected the abandoned run to be settled"
    service.close()
    runtime.close()
def test_pending_billing_run_survives_restart_and_resume_never_replays_provider(tmp_path: Path) -> None:
    database = tmp_path / "workbench.sqlite3"
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime, FailingSettlementCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])
    assert len(runtime.requests) == 1
    pending = service.list_pending_billing_runs(actor)
    assert pending["total"] == 1
    assert pending["runs"][0]["batch_id"] == batch["id"]
    run_id = pending["runs"][0]["id"]
    expected_freeze = pending["runs"][0]["freeze_id"]
    service.close()

    replacement_runtime = ListingOnlyRuntime([])
    coordinator = RecoveringSettlementCoordinator()
    recovered = PodCustomizationService(
        database,
        tmp_path / "pod-assets",
        replacement_runtime,
        billing_coordinator=coordinator,
        start_workers=True,
    )
    result = recovered.resume_billing_run(actor, run_id)

    assert result["status"] == "settled"
    assert coordinator.regrants == [(actor.workspace_id, actor.id, expected_freeze)]
    assert len(coordinator.settlements) == 1
    assert replacement_runtime.requests == []
    statuses = {outcome.call_id: outcome.status for outcome in coordinator.settlements[0][1]}
    assert statuses[f"{batch['id']}:style:1:image:1"] == "success"
    assert statuses[f"{batch['id']}:style:1:image:2"] == "no_return"

    other_workspace = Actor(
        id=actor.id,
        username=actor.username,
        role=actor.role,
        workspace_id="workspace-b",
    )
    with pytest.raises(Exception, match="not found"):
        recovered.resume_billing_run(other_workspace, run_id)
    other_owner = Actor(
        id="designer-2",
        username="other",
        role=actor.role,
        workspace_id=actor.workspace_id,
    )
    with pytest.raises(Exception, match="not found"):
        recovered.resume_billing_run(other_owner, run_id)
    recovered.close()
    runtime.close()
    replacement_runtime.close()


def test_persistent_billing_rows_never_store_grant_secrets(tmp_path: Path) -> None:
    import sqlite3

    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)
    service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
        serialized = "\n".join(
            "|".join(str(value) for value in row)
            for row in connection.execute("SELECT * FROM pod_customization_billing_runs")
        )
    assert "test-wuyin-key" not in serialized
    assert "test-ark-key" not in serialized
    service.close()
    runtime.close()


def test_unavailable_grant_fails_unstarted_calls_without_billing_recovery(tmp_path: Path) -> None:
    first = _grid([_pattern(index) for index in range(4)])
    second = _grid([_pattern(index) for index in range(10, 14)])
    grant = ExpiringGrant()
    runtime = ExpiringRuntime([first, second])
    runtime.executor.shutdown(wait=True, cancel_futures=True)
    runtime.executor = ThreadPoolExecutor(max_workers=1)
    service = _service(tmp_path, runtime, ExpiringCoordinator(grant))
    actor = _actor()
    template = _ready_template(service, actor)
    request = _batch_request_for_test(template["id"]).model_copy(update={"count": 2})
    batch = service.create_batch(actor, request, enqueue=False)

    service.worker.process_batch(batch["id"])

    result = service.get_batch(actor, batch["id"])
    assert result["status"] in {"failed", "partial_failure"}
    assert result["failed_count"] == 2
    assert service.list_pending_billing_runs(actor)["runs"] == []
    assert len(runtime.requests) == 1
    assert len(service.billing_coordinator.settlements) == 1
    service.close()
    runtime.close()


def test_started_call_after_crash_is_neither_replayed_nor_guessed_as_success(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    coordinator = RecoveringSettlementCoordinator()
    service = _service(tmp_path, runtime, coordinator)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    stored = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)[0]
    first_call = stored["plan"]["calls"][0]
    service.repository.start_billing_call(
        stored["action_key"], first_call["call_id"], first_call["feature"]
    )
    service.repository.recover_billing_runs()

    with pytest.raises(Exception, match="uncertain"):
        service.resume_billing_run(actor, stored["run_id"])

    refreshed = service.repository.get_billing_run(
        stored["run_id"], actor.workspace_id, actor.id
    )
    assert refreshed["status"] == "settlement_pending"
    assert refreshed["outcomes"][0]["status"] == "started"
    assert coordinator.regrants == []
    assert coordinator.settlements == []
    assert runtime.requests == []
    service.close()
    runtime.close()


def test_batch_preflight_rejects_invalid_template_before_remote_freeze(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    coordinator = BillingCoordinator()
    service = _service(tmp_path, runtime, coordinator)
    actor = _actor()
    request = _batch_request_for_test("missing-template")

    with pytest.raises(Exception, match="not found"):
        service.create_batch(actor, request, enqueue=False)

    assert coordinator.freezes == []
    service.close()
    runtime.close()


def test_local_batch_insert_failure_compensates_frozen_plan_with_no_return(
    tmp_path: Path, monkeypatch
) -> None:
    runtime = ListingOnlyRuntime([])
    coordinator = BillingCoordinator()
    service = _service(tmp_path, runtime, coordinator)
    actor = _actor()
    template = _ready_template(service, actor)
    request = _batch_request_for_test(template["id"])
    monkeypatch.setattr(
        service.repository,
        "create_batch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        service.create_batch(actor, request, enqueue=False)

    assert len(coordinator.settlements) == 1
    assert {outcome.status for outcome in coordinator.settlements[0][1]} == {"no_return"}
    stored = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
    assert stored == []
    service.close()
    runtime.close()


def test_ledger_attach_failure_keeps_intent_without_compensation_settlement(
    tmp_path: Path, monkeypatch
) -> None:
    """回填失败只保留意图行，不再走「全 no_return 结算」补偿（Task 4）。

    补偿快路径会在服务端已冻结、本地无快照时直接把钱退掉，既丢账又丢冻结；
    现在改由启动对账用同一个 action_key 重放接管。
    """
    runtime = ListingOnlyRuntime([])
    coordinator = BillingCoordinator()
    service = _service(tmp_path, runtime, coordinator)
    actor = _actor()
    monkeypatch.setattr(
        service.repository,
        "attach_billing_freeze",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("ledger unavailable")),
    )

    with pytest.raises(OSError, match="ledger unavailable"):
        service._freeze_batch(actor, "batch-ledger-failure", 1)

    assert coordinator.settlements == []
    stored = service.repository.find_billing_run_by_action_key(
        "pod:batch:batch-ledger-failure:initial"
    )
    assert stored is not None
    assert stored["status"] == "intent"
    assert stored["freeze_id"] is None
    service.close()
    runtime.close()


def test_orphaned_persisted_batch_run_refunds_without_leaking_worker_state(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    coordinator = BillingCoordinator()
    service = _service(tmp_path, runtime, coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "missing-local-batch", 1)
    stored = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)[0]

    service.worker.process_batch("missing-local-batch", run)

    refreshed = service.repository.get_billing_run(
        stored["run_id"], actor.workspace_id, actor.id
    )
    assert refreshed["status"] == "settled"
    assert {outcome.status for outcome in coordinator.settlements[0][1]} == {"no_return"}
    assert "missing-local-batch" not in service.worker._billing_runs
    service.close()
    runtime.close()


def test_worker_shutdown_cancels_queue_without_waiting_for_running_provider_work(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    blocker = threading.Event()
    service.worker._coordinator.submit(blocker.wait)

    started = time.monotonic()
    service.worker.close()
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    with pytest.raises(RuntimeError, match="shutting down"):
        service.worker.submit("never-started")
    blocker.set()
    runtime.close()


def test_worker_runs_only_one_batch_level_action_at_a_time(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    release_second = threading.Event()

    def first_action() -> None:
        first_started.set()
        release_first.wait(timeout=2)

    def second_action() -> None:
        second_started.set()
        release_second.wait(timeout=2)

    first = service.worker.submit_billing_action("first-batch", first_action)
    assert first_started.wait(timeout=1)
    second = service.worker.submit_billing_action("second-batch", second_action)
    started_while_first_was_running = False
    try:
        started_while_first_was_running = second_started.wait(timeout=0.1)
    finally:
        release_first.set()
        first.result(timeout=1)
        second_started.wait(timeout=1)
        release_second.set()
        second.result(timeout=1)
        service.close()
        runtime.close()

    assert started_while_first_was_running is False
    assert second_started.is_set()


def test_direct_batch_execution_uses_the_same_serial_gate(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    def process_authorized(batch_id: str, _run) -> None:
        if batch_id == "first-batch":
            first_started.set()
            release_first.wait(timeout=2)
        else:
            second_started.set()

    service.worker._process_batch_authorized = process_authorized
    first_run = SimpleNamespace(action_key="first-run", settle=lambda: None)
    second_run = SimpleNamespace(action_key="second-run", settle=lambda: None)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.worker.process_batch, "first-batch", first_run)
        assert first_started.wait(timeout=1)
        second = executor.submit(service.worker.process_batch, "second-batch", second_run)
        started_while_first_was_running = second_started.wait(timeout=0.1)
        release_first.set()
        first.result(timeout=1)
        second.result(timeout=1)

    service.close()
    runtime.close()
    assert started_while_first_was_running is False
    assert second_started.is_set()


def test_manual_title_retry_queues_on_batch_coordinator(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    retry_started = threading.Event()
    release_retry = threading.Event()

    class RejectingTitleRuntime:
        def submit(self, *_args, **_kwargs):
            raise AssertionError("manual title retry must not occupy the internal title pool while queued")

    def regenerate_title(*_args) -> None:
        retry_started.set()
        release_retry.wait(timeout=2)

    service.worker.title_runtime = RejectingTitleRuntime()
    service.worker.regenerate_title = regenerate_title
    future = service.worker.submit_title_regeneration("batch-1", 1)
    assert retry_started.wait(timeout=1)
    release_retry.set()
    future.result(timeout=1)
    service.close()
    runtime.close()


def test_batch_failed_retry_queues_one_serial_worker_action(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    started = threading.Event()
    release = threading.Event()
    received: list[tuple[object, ...]] = []

    def process_batch_retry(*args) -> None:
        received.append(args)
        started.set()
        release.wait(timeout=2)

    service.worker.process_batch_retry = process_batch_retry
    run = SimpleNamespace(action_key="batch-retry-run", settle=lambda: None)
    future = service.worker.submit_batch_retry("batch-1", (1,), (2,), run)
    assert started.wait(timeout=1)
    release.set()
    future.result(timeout=1)

    assert received == [("batch-1", (1,), (2,), run)]
    service.close()
    runtime.close()


def test_completed_future_callback_is_registered_outside_the_future_lock(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    key = ("fast-action", "batch-1")
    completed: Future[None] = Future()
    completed.set_result(None)
    with service.worker._futures_lock:
        service.worker._futures[key] = completed

    service.worker._attach_forget_callback(key, completed)

    assert key not in service.worker._futures
    service.close()
    runtime.close()


def test_stale_future_callback_does_not_forget_its_replacement(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    key = ("same-action", "batch-1")
    stale: Future[None] = Future()
    replacement: Future[None] = Future()
    with service.worker._futures_lock:
        service.worker._futures[key] = replacement

    service.worker._forget(key, stale)

    assert service.worker._futures[key] is replacement
    replacement.cancel()
    service.close()
    runtime.close()


def test_direct_action_waiting_for_serial_gate_aborts_after_close(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    def process_authorized(batch_id: str, _run) -> None:
        if batch_id == "first-batch":
            first_started.set()
            release_first.wait(timeout=2)
        else:
            second_started.set()

    service.worker._process_batch_authorized = process_authorized
    run = SimpleNamespace(action_key="run", settle=lambda: None)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.worker.process_batch, "first-batch", run)
        assert first_started.wait(timeout=1)
        second = executor.submit(service.worker.process_batch, "second-batch", run)
        service.worker.close()
        release_first.set()
        first.result(timeout=1)
        with pytest.raises(RuntimeError, match="shutting down"):
            second.result(timeout=1)

    assert second_started.is_set() is False
    runtime.close()


def test_direct_trial_settlement_resume_never_replays_provider(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime, FailingSettlementCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)

    with pytest.raises(OSError, match="billing network unavailable"):
        service.run_direct_listing_trial(
            actor,
            DirectListingTrialCreate(
                template_id=template["id"],
                business_fields=BusinessFields(product_name="Canvas tote"),
            ),
        )
    assert len(runtime.requests) == 1
    run = next(
        row
        for row in service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
        if row["action_type"] == "direct_trial"
    )
    coordinator = RecoveringSettlementCoordinator()
    service.billing_coordinator = coordinator

    resumed = service.resume_billing_run(actor, run["run_id"])

    assert resumed["status"] == "settled"
    assert len(runtime.requests) == 1
    assert len(coordinator.settlements) == 1
    service.close()
    runtime.close()


def test_batch_resume_enqueue_returns_without_processing_inline(tmp_path: Path, monkeypatch) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, RecoveringSettlementCoordinator())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    run = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)[0]
    service.repository.mark_billing_pending(run["action_key"], "interrupted")
    submitted: list[tuple[str, object]] = []
    monkeypatch.setattr(
        service.worker,
        "submit",
        lambda batch_id, billing_run: submitted.append((batch_id, billing_run)),
    )

    response = service.resume_billing_run(actor, run["run_id"], enqueue=True)
    duplicate = service.resume_billing_run(actor, run["run_id"], enqueue=True)

    assert response["status"] == "authorized"
    assert duplicate["status"] == "authorized"
    assert [entry[0] for entry in submitted] == [batch["id"]]
    assert runtime.requests == []
    service.close()
    runtime.close()


def test_billing_resume_claim_is_atomic_for_concurrent_requests(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, BillingCoordinator())
    actor = _actor()
    run = service._freeze_batch(actor, "concurrent-resume", 1)
    stored = service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)[0]
    service.repository.mark_billing_pending(stored["action_key"], "interrupted")

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _index: service.repository.claim_billing_resume(
                    stored["run_id"], actor.workspace_id, actor.id
                ),
                range(2),
            )
        )

    assert sorted(results) == [False, True]
    service.worker.process_batch("concurrent-resume", run)
    service.close()
    runtime.close()


def _listing_fields(
    *,
    name: str = "Default SKU",
    declared_price: float = 18.5,
    weight_g: float = 450,
    length_cm: float = 30,
    width_cm: float = 20,
    height_cm: float = 10,
    suggested_price_usd: float = 29.99,
    category_name: str = "家居收纳 > 包袋",
) -> ListingFields:
    """新契约的上架信息：申报价在 SKU 上，长宽高由 spec_card 尺寸详情表承载。"""

    return ListingFields(
        suggested_price_usd=suggested_price_usd,
        category_name=category_name,
        skus=[{"name": name, "declared_price": declared_price, "weight_g": weight_g}],
        spec_card={
            "cells": [
                ["尺寸图", "长", "宽", "高"],
                [name, str(length_cm), str(width_cm), str(height_cm)],
            ]
        },
    )


def _batch_request_for_test(template_id: str, *, count: int = 1) -> BatchCreate:
    return BatchCreate(
        template_id=template_id,
        count=count,
        prompt_version="v1",
        business_fields=BusinessFields(product_name="Tote bag", product_category="bags"),
        listing_fields=_listing_fields(),
    )


def test_full_batch_sends_ordered_structure_views_to_doubao(tmp_path: Path, monkeypatch) -> None:
    import wh_local.modules.pod_customization.worker as worker_module

    monkeypatch.setattr(
        worker_module,
        "resolve_pod_image_model",
        lambda: "doubao-seedream-5-0-flash-260915",
    )
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime)
    actor = _actor()
    scene = Image.new("RGB", (240, 200), "#e9ecef")
    side = Image.new("RGB", (240, 200), "#dfe3e8")
    dimension = Image.new("RGB", (240, 200), "#f0e6f2")
    template = service.upload_template(
        actor,
        name="Acrylic stand",
        filename="front.png",
        content=_encode(scene),
        views=[
            {"role": "side", "filename": "side.png", "content": _encode(side)},
            {"role": "dimension", "filename": "size.png", "content": _encode(dimension)},
        ],
    )
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    request = runtime.requests[0]
    # 主图永远第一；dimension 只用于识图，绝不进生图参考图。
    assert [image.role for image in request.reference_images] == ["product_primary", "product_side"]
    assert request.reference_images[0].content == _encode(scene)
    assert request.template_image == b""
    service.close()
    runtime.close()


def test_full_batch_falls_back_to_single_image_on_suchuang(tmp_path: Path, monkeypatch) -> None:
    import wh_local.modules.pod_customization.worker as worker_module

    monkeypatch.setattr(
        worker_module,
        "resolve_pod_image_model",
        lambda: "image_gpt_2.5",
    )
    runtime = ListingOnlyRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime)
    actor = _actor()
    scene = Image.new("RGB", (240, 200), "#e9ecef")
    side = Image.new("RGB", (240, 200), "#dfe3e8")
    template = service.upload_template(
        actor,
        name="Acrylic stand",
        filename="front.png",
        content=_encode(scene),
        views=[{"role": "side", "filename": "side.png", "content": _encode(side)}],
    )
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    request = runtime.requests[0]
    # 速创边缘化：第一版只保证豆包多图，命中速创时行为等同现状（单主图）。
    assert request.reference_images == ()
    assert request.template_image == _encode(scene)
    service.close()
    runtime.close()

def _ready_template(service: PodCustomizationService, actor: Actor) -> dict:
    scene = Image.new("RGB", (240, 200), "#e9ecef")
    return service.upload_template(actor, name="Fixed tote scene", filename="scene.png", content=_encode(scene))


def _create_batch(
    service: PodCustomizationService,
    actor: Actor,
    template_id: str,
    *,
    count: int = 20,
) -> dict:
    return service.create_batch(
        actor,
        BatchCreate(
            template_id=template_id,
            count=count,
            prompt_version="v1",
            business_fields=BusinessFields(
                product_name="Tote bag", product_category="bags", design_theme="modern botanical"
            ),
            listing_fields=_listing_fields(),
            creative_prompt="bold but uncluttered",
        ),
        enqueue=False,
    )


def _prepare_batch_retry_candidates(service: PodCustomizationService, batch_id: str) -> None:
    """Make style 1 an image failure and style 2 a title-only failure."""
    with service.repository._connect() as connection:
        connection.execute(
            """UPDATE pod_customization_style_grid_results
               SET status = 'failed', error_message = 'image provider failed'
               WHERE batch_id = ? AND style_index = 1""",
            (batch_id,),
        )
        connection.execute(
            """UPDATE pod_customization_style_grid_results
               SET status = 'completed', pattern_asset_id = 'pattern', composite_asset_id = 'composite'
               WHERE batch_id = ? AND style_index = 2""",
            (batch_id,),
        )
        rows = connection.execute(
            """SELECT result_id, variant_index FROM pod_customization_style_grid_results
               WHERE batch_id = ? AND style_index = 2""",
            (batch_id,),
        ).fetchall()
        connection.executemany(
            """INSERT INTO pod_customization_style_grid_publications
               (result_id, role, public_url, updated_at)
               VALUES (?, ?, ?, datetime('now'))""",
            [
                (row["result_id"], f"role-{row['variant_index']}", f"https://example.test/{row['variant_index']}")
                for row in rows
            ],
        )
        connection.execute(
            """UPDATE pod_customization_style_titles
               SET status = 'failed', style_task_id = 'failed-style-task', error_message = 'title provider failed'
               WHERE batch_id = ? AND style_index IN (1, 2)""",
            (batch_id,),
        )
        connection.execute(
            """UPDATE pod_customization_batches
               SET status = 'partial_failure' WHERE batch_id = ?""",
            (batch_id,),
        )


@pytest.mark.parametrize("terminal_status", ["partial_failure", "cancelled"])
def test_batch_retry_claims_mixed_image_and_title_failures_in_one_durable_action(
    tmp_path: Path, terminal_status: str
) -> None:
    runtime = ListingOnlyRuntime([])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing, title_runtime=object())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_batches SET status = ? WHERE batch_id = ?",
            (terminal_status, batch["id"]),
        )
    submitted: list[tuple[object, ...]] = []
    service.worker.submit_batch_retry = lambda *args: submitted.append(args)

    result = service.retry_failed(
        actor,
        batch["id"],
        image_style_indices=[1],
        title_style_indices=[2],
    )
    refreshed = service.get_batch(actor, batch["id"])
    billing_run = next(
        row
        for row in service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
        if row["target_id"] == "batch_retry"
    )

    assert result == {
        "image_style_indices": [1],
        "title_style_indices": [2],
        "submitted_image_style_count": 1,
        "submitted_title_style_count": 1,
    }
    assert [item["status"] for item in refreshed["items"][:4]] == ["generating_pattern"] * 4
    assert refreshed["style_titles"][0]["status"] == "queued"
    assert refreshed["style_titles"][1]["status"] == "generating"
    assert billing_run["action_type"] == "style_retry"
    assert billing_run["target_id"] == "batch_retry"
    assert billing_run["action_payload"] == {
        "retry_mode": "batch",
        "image_style_indices": [1],
        "title_style_indices": [2],
    }
    assert submitted and submitted[0][1:3] == ((1,), (2,))
    service.close()
    runtime.close()


@pytest.mark.parametrize("blocked_status", ["billing_auth_required"])
def test_batch_retry_does_not_resurrect_legacy_auth_status(
    tmp_path: Path, blocked_status: str
) -> None:
    runtime = ListingOnlyRuntime([])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing, title_runtime=object())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    with service.repository._connect() as connection:
        connection.execute(
            """UPDATE pod_customization_batches
               SET status = ? WHERE batch_id = ?""",
            (blocked_status, batch["id"]),
        )

    with pytest.raises(PodRepositoryError, match="must settle") as raised:
        service.retry_failed(
            actor, batch["id"], image_style_indices=[1], title_style_indices=[2]
        )

    assert raised.value.status_code == 409
    # 预检在冻结前拒绝：除初始批次创建外，未新增任何计费任务。
    assert len(billing.freezes) == 1
    assert service.get_batch(actor, batch["id"])["status"] == blocked_status
    service.close()
    runtime.close()


def test_batch_retry_accepts_settlement_pending_batch_without_old_billing_recovery(
    tmp_path: Path,
) -> None:
    runtime = ListingOnlyRuntime([])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing, title_runtime=object())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    with service.repository._connect() as connection:
        connection.execute(
            """UPDATE pod_customization_batches
               SET status = 'settlement_pending' WHERE batch_id = ?""",
            (batch["id"],),
        )
    service.worker.submit_batch_retry = lambda *_args: None
    result = service.retry_failed(actor, batch["id"], image_style_indices=[1], title_style_indices=[2])

    assert result["image_style_indices"] == [1]
    assert result["title_style_indices"] == [2]
    assert len(billing.freezes) == 2
    service.close()
    runtime.close()


def test_batch_retry_billing_resume_reuses_the_persisted_selection(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    billing = RecoveringSettlementCoordinator()
    service = _service(tmp_path, runtime, billing, title_runtime=object())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    service.worker.submit_batch_retry = lambda *_args: None
    service.retry_failed(
        actor,
        batch["id"],
        image_style_indices=[1],
        title_style_indices=[2],
    )
    stored = next(
        row
        for row in service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)
        if row["target_id"] == "batch_retry"
    )
    service.repository.mark_billing_pending(stored["action_key"], "interrupted")
    resumed: list[tuple[object, ...]] = []
    service.worker.process_batch_retry = lambda *args: resumed.append(args)

    result = service.resume_billing_run(actor, stored["run_id"], enqueue=False)

    assert result["id"] == stored["run_id"]
    assert resumed and resumed[0][1:3] == ((1,), (2,))
    service.close()
    runtime.close()


def test_batch_retry_rejects_a_fully_completed_style_before_freezing(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    freezes_before = len(billing.freezes)
    before = service.get_batch(actor, batch["id"])

    with pytest.raises(PodRepositoryError, match="unfinished images") as captured:
        service.retry_failed(
            actor,
            batch["id"],
            image_style_indices=[2],
            title_style_indices=[],
        )

    assert captured.value.status_code == 409
    assert len(billing.freezes) == freezes_before
    assert service.get_batch(actor, batch["id"])["items"] == before["items"]
    service.close()
    runtime.close()


def test_batch_retry_accepts_a_partially_completed_style(tmp_path: Path) -> None:
    """断电中断会留下「部分完成」的款式：该款必须能整款重试，而不是被卡死。"""
    runtime = ListingOnlyRuntime([])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing, title_runtime=object())
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    _prepare_batch_retry_candidates(service, batch["id"])
    with service.repository._connect() as connection:
        connection.execute(
            """UPDATE pod_customization_style_grid_results
               SET status = 'completed', pattern_asset_id = 'pattern', composite_asset_id = 'composite'
               WHERE batch_id = ? AND style_index = 1 AND variant_index = 1""",
            (batch["id"],),
        )
    service.worker.submit_batch_retry = lambda *_args: None

    service.retry_failed(actor, batch["id"], image_style_indices=[1], title_style_indices=[])

    with service.repository._connect() as connection:
        statuses = [
            row["status"] for row in connection.execute(
                """SELECT status FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND style_index = 1 ORDER BY variant_index""",
                (batch["id"],),
            ).fetchall()
        ]
    assert statuses == ["generating_pattern"] * 4
    service.close()
    runtime.close()


def test_worker_makes_one_initial_grid_call_per_style_and_keeps_four_results_together(tmp_path: Path) -> None:
    patterns = [_pattern(index) for index in range(80)]
    runtime = ListingOnlyRuntime([_grid(patterns[index:index + 4]) for index in range(0, 80, 4)])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 20
    assert all(request.template_image for request in runtime.requests)
    assert [request.attempt for request in runtime.requests] == [1] * 20
    assert len({request.prompt for request in runtime.requests}) == 20
    assert all("Style creative signature: STYLE-" in request.prompt for request in runtime.requests)
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 20
    assert stored["style_grid"] is True
    assert len(stored["items"]) == 80
    assert [(item["style_index"], item["variant_index"]) for item in stored["items"][:4]] == [
        (1, 1), (1, 2), (1, 3), (1, 4),
    ]
    assert all(item["status"] == "completed" for item in stored["items"])
    assert [item["role"] for item in stored["items"][:4]] == ["lifestyle", "detail_a", "detail_b", "hero"]
    assert all(
        item["public_url"].startswith("/api/pod-customization/assets/")
        for item in stored["items"]
    )
    # hero 若叠了规格卡，public_url 指向卡片资产；其余角色与成品资产一致。
    assert all(
        item["public_url"] == item["composite_preview_url"]
        for item in stored["items"]
        if item["role"] != "hero"
    )
    assert runtime.publications == []
    assert all(item["pattern_fingerprint"] for item in service.repository.get_batch_internal(batch["id"])["items"])
    assert len({item["pattern_fingerprint"] for item in service.repository.get_batch_internal(batch["id"])["items"][:4]}) == 4
    assert all(
        item["composite_preview_url"].startswith("/api/pod-customization/assets/")
        for item in stored["items"]
    )
    assert all(
        item["composite_download_url"].startswith("/api/pod-customization/assets/")
        for item in stored["items"]
    )
    service.close()
    runtime.close()


def _spec_card_batch_request(
    template_id: str,
    *,
    count: int = 1,
    cells: tuple[tuple[str, ...], ...] = (("尺寸", "30 × 20 × 10 cm"), ("材质", "帆布")),
    style: str = "light",
    corner: str = "bottom-right",
    enabled: bool = True,
    display_unit: str = "cm",
) -> BatchCreate:
    return BatchCreate(
        template_id=template_id,
        count=count,
        prompt_version="v1",
        business_fields=BusinessFields(product_name="Tote bag", product_category="bags"),
        listing_fields=ListingFields(
            suggested_price_usd=29.99,
            category_name="家居收纳 > 包袋",
            skus=[{"name": "Default SKU", "declared_price": 18.5, "weight_g": 450}],
            spec_card={
                "enabled": enabled,
                "style": style,
                "corner": corner,
                "display_unit": display_unit,
                "cells": [list(row) for row in cells],
            },
        ),
    )


def _assets_of_kind(service: PodCustomizationService, kind: str) -> list[dict]:
    with service.repository._connect() as connection:
        rows = connection.execute(
            "SELECT * FROM pod_customization_assets WHERE kind = ? ORDER BY created_at, rowid",
            (kind,),
        ).fetchall()
    return [dict(row) for row in rows]


def _asset_row(service: PodCustomizationService, asset_id: str) -> dict:
    with service.repository._connect() as connection:
        row = connection.execute(
            "SELECT * FROM pod_customization_assets WHERE asset_id = ?", (asset_id,)
        ).fetchone()
    assert row is not None
    return dict(row)


def _published_digest(public_url: str) -> str:
    return public_url.rsplit("/", 1)[-1].split(".", 1)[0]


def test_style_grid_composites_the_spec_card_onto_the_hero_panel_only(tmp_path: Path) -> None:
    grid = _grid([_pattern(index) for index in range(4)])
    runtime = ListingOnlyRuntime([grid])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _spec_card_batch_request(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])
    internal = service.repository.get_batch_internal(batch["id"])

    assert stored["status"] == "completed"
    assert runtime.publications == []
    card_assets = _assets_of_kind(service, "direct_listing_panel_card")
    assert len(card_assets) == 1
    rows_by_role = {item["role"]: item for item in internal["items"]}
    payloads_by_role = {item["role"]: item for item in stored["items"]}
    assert set(rows_by_role) == {"hero", "detail_a", "detail_b", "lifestyle"}
    # hero 的 public_url 指向卡片图，其它三格指向各自的干净母版（本地资产预览地址）。
    assert payloads_by_role["hero"]["public_url"] == (
        f"/api/pod-customization/assets/{card_assets[0]['asset_id']}"
    )
    assert card_assets[0]["filename"] == "style-1-hero-card.jpg"
    for role in ("detail_a", "detail_b", "lifestyle"):
        master = _asset_row(service, rows_by_role[role]["pattern_asset_id"])
        assert master["kind"] == "direct_listing_panel"
        assert payloads_by_role[role]["public_url"] == (
            f"/api/pod-customization/assets/{master['asset_id']}"
        )
    # 干净母版没有被卡片改写：hero（右下=素材图）的母版资产仍是拆分出来的第四格像素。
    from wh_local.modules.pod_customization.images import split_grid_2x2

    hero_master = _asset_row(service, rows_by_role["hero"]["pattern_asset_id"])
    assert hero_master["kind"] == "direct_listing_panel"
    assert hero_master["sha256"] == hashlib.sha256(split_grid_2x2(grid)[3]).hexdigest()
    assert hero_master["sha256"] != card_assets[0]["sha256"]
    service.close()
    runtime.close()


def test_style_grid_converts_spec_card_centimetres_to_selected_inches(tmp_path: Path, monkeypatch) -> None:
    from wh_local.modules.pod_customization import spec_card

    grid = _grid([_pattern(index) for index in range(4)])
    runtime = ListingOnlyRuntime([grid])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(
        actor,
        _spec_card_batch_request(
            template["id"],
            cells=(("SKU", "Length", "Width", "Height"), ("A", "25.4", "50.8", "76.2")),
            display_unit="in",
        ),
        enqueue=False,
    )
    captured: list[tuple[tuple[str, ...], ...]] = []
    original = spec_card.render_spec_card

    def capture(base_content, request, **kwargs):
        captured.append(request.cells)
        return original(base_content, request, **kwargs)

    monkeypatch.setattr(spec_card, "render_spec_card", capture)
    service.worker.process_batch(batch["id"])

    assert captured == [
        (("SKU", "Length (in)", "Width (in)", "Height (in)"), ("A", "10", "20", "30"))
    ]
    service.close()
    runtime.close()


def test_style_grid_spec_card_render_failure_publishes_the_clean_panel(tmp_path: Path, monkeypatch) -> None:
    from wh_local.modules.pod_customization import spec_card

    grid = _grid([_pattern(index) for index in range(4)])
    runtime = ListingOnlyRuntime([grid])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _spec_card_batch_request(template["id"]), enqueue=False)

    def boom(*_args, **_kwargs):
        raise spec_card.SpecCardRenderError("no usable font for the spec card renderer")

    monkeypatch.setattr(spec_card, "render_spec_card", boom)
    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    internal = service.repository.get_batch_internal(batch["id"])
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 1
    assert _assets_of_kind(service, "direct_listing_panel_card") == []
    for item, internal_item in zip(stored["items"], internal["items"], strict=True):
        master = _asset_row(service, internal_item["pattern_asset_id"])
        assert master["kind"] == "direct_listing_panel"
        assert item["public_url"] == (
            f"/api/pod-customization/assets/{master['asset_id']}"
        )
    service.close()
    runtime.close()


def test_style_regeneration_composites_the_spec_card_again(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([
        _grid([_pattern(index) for index in range(4)]),
        _grid([_pattern(index) for index in range(40, 44)]),
    ])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _spec_card_batch_request(template["id"]), enqueue=False)
    service.worker.process_batch(batch["id"])
    assert len(_assets_of_kind(service, "direct_listing_panel_card")) == 1

    service.regenerate_style(actor, batch["id"], 1, creative_prompt="smaller tiles", enqueue=True)
    with service.worker._futures_lock:
        future = service.worker._futures[("regenerate-style", f"{batch['id']}:1")]
    future.result(timeout=10)

    card_assets = _assets_of_kind(service, "direct_listing_panel_card")
    assert len(card_assets) == 2
    hero = next(item for item in service.get_batch(actor, batch["id"])["items"] if item["role"] == "hero")
    assert hero["public_url"] == f"/api/pod-customization/assets/{card_assets[-1]['asset_id']}"
    service.close()
    runtime.close()


def test_style_grid_skips_spec_card_composition_when_disabled(tmp_path: Path) -> None:
    grid = _grid([_pattern(index) for index in range(4)])
    runtime = ListingOnlyRuntime([grid])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(
        actor,
        _spec_card_batch_request(template["id"], enabled=False, cells=(("尺寸", "30cm"),)),
        enqueue=False,
    )

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert stored["status"] == "completed"
    assert _assets_of_kind(service, "direct_listing_panel_card") == []
    assert runtime.publications == []
    service.close()
    runtime.close()


def test_style_grid_retries_one_generation_failure_only_once(tmp_path: Path) -> None:
    first = [_pattern(index) for index in range(4)]
    retry = [_pattern(index) for index in range(20, 24)]
    runtime = ListingOnlyRuntime([RuntimeError("temporary generation failure"), _grid(first), _grid(retry)])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=2)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 3
    assert sorted(request.attempt for request in runtime.requests) == [1, 1, 2]
    assert sum("RETRY ATTEMPT 2 OF 2" in request.prompt for request in runtime.requests) == 1
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 2
    service.close()
    runtime.close()


def test_style_grid_auto_retries_transient_generation_failure_once(tmp_path: Path) -> None:
    from wh_local.modules.pod_customization.worker import _is_retryable_generation_error
    from wh_local.modules.product_processing.infrastructure.media import MediaProcessingError

    # Classifier: transient/timeout is retryable; billing/auth/non-retryable and
    # plain errors are not.
    assert _is_retryable_generation_error(MediaProcessingError("timeout", status_class="transient"))
    assert _is_retryable_generation_error(MediaProcessingError("bad", status_class="gateway_unavailable"))
    assert not _is_retryable_generation_error(MediaProcessingError("bad", status_class="non_retryable_4xx"))
    assert not _is_retryable_generation_error(MediaProcessingError("bad", status_class="billing_forbidden"))
    assert not _is_retryable_generation_error(RuntimeError("plain"))

    first = [_pattern(index) for index in range(4)]
    retry = [_pattern(index) for index in range(24, 28)]
    runtime = ListingOnlyRuntime([
        MediaProcessingError("速创图片任务超时：slow", status_class="transient"),
        _grid(first),
        _grid(retry),
    ])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=2)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    # one style failed transiently on attempt 1 and was auto-retried (attempt 2)
    assert len(runtime.requests) == 3
    assert sorted(request.attempt for request in runtime.requests) == [1, 1, 2]
    assert sum("RETRY ATTEMPT 2 OF 2" in request.prompt for request in runtime.requests) == 1
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 2
    service.close()
    runtime.close()


def test_style_grid_accepts_similar_detail_panels_without_retry(tmp_path: Path) -> None:
    shared_detail = _pattern(70)
    near_duplicate_detail = shared_detail.copy()
    near_duplicate_detail.putpixel((95, 95), (1, 2, 3))
    first = _grid([_pattern(1), shared_detail, _pattern(2), _pattern(3)])
    duplicate = _grid([_pattern(4), near_duplicate_detail, _pattern(5), _pattern(6)])
    retry = _grid([_pattern(7), _pattern(71), _pattern(8), _pattern(9)])
    runtime = ListingOnlyRuntime([first, duplicate, retry])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=2)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 2
    assert sorted(request.attempt for request in runtime.requests) == [1, 1]
    assert stored["status"] == "completed"
    fingerprints = [
        item["pattern_fingerprint"]
        for item in service.repository.get_batch_internal(batch["id"])["items"]
        if item["variant_index"] == 2
    ]
    assert len(set(fingerprints)) == 2
    service.close()
    runtime.close()


def test_style_grid_accepts_text_like_panel_without_retry(tmp_path: Path) -> None:
    first_panels = [_pattern(index + 1) for index in range(4)]
    first_panels[0] = _pattern(90, text_error=True)
    runtime = ListingOnlyRuntime([_grid(first_panels)])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=1)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 1
    assert [request.attempt for request in runtime.requests] == [1]
    assert stored["status"] == "completed"
    assert all(item["status"] == "completed" for item in stored["items"])
    service.close()
    runtime.close()


def test_style_grid_accepts_duplicate_panels_without_retry(tmp_path: Path) -> None:
    duplicate = _pattern(201)
    runtime = ListingOnlyRuntime([
        _grid([duplicate, duplicate, duplicate, duplicate]),
        _grid([_pattern(120 + index) for index in range(4)]),
    ])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=1)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 1
    assert stored["status"] == "completed"
    fingerprints = [
        item["pattern_fingerprint"]
        for item in service.repository.get_batch_internal(batch["id"])["items"]
    ]
    assert len(fingerprints) == 4
    assert len(set(fingerprints)) == 1
    service.close()
    runtime.close()


def test_style_grid_stops_after_second_generation_failure(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([RuntimeError("first failure"), RuntimeError("second failure")])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=1)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 2
    assert [request.attempt for request in runtime.requests] == [1, 2]
    assert stored["status"] == "failed"
    assert stored["failed_count"] == 1
    service.close()
    runtime.close()


def test_style_grid_skips_cos_publication_even_if_cos_would_fail(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime(
        [_grid([_pattern(index) for index in range(4)])],
        publish_failures={"detail_a": 1},
    )
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=1)

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])

    assert len(runtime.requests) == 1
    assert runtime.publications == []
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 1
    assert all(
        item["public_url"].startswith("/api/pod-customization/assets/")
        for item in stored["items"]
    )
    service.close()
    runtime.close()


def test_worker_retries_failed_style_once_without_moving_results_between_styles(tmp_path: Path) -> None:
    patterns = [_pattern(index) for index in range(76)]
    grids: list[bytes | Exception] = [
        _grid(patterns[index:index + 4]) for index in range(0, 76, 4)
    ]
    grids.append(RuntimeError("listing request failed"))
    runtime = FakePodRuntime(grids)
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])

    service.worker.process_batch(batch["id"])
    stored = service.get_batch(actor, batch["id"])
    assert len(runtime.requests) == 21
    assert [request.attempt for request in runtime.requests].count(1) == 20
    assert [request.attempt for request in runtime.requests].count(2) == 1
    assert stored["refill_call_count"] == 0
    assert stored["status"] == "partial_failure"
    assert stored["completed_count"] == 19
    assert stored["failed_count"] == 1
    assert not any(item["status"] == "awaiting_selection" for item in stored["items"])
    service.close()
    runtime.close()


def test_single_item_scene_optimization_is_optional_and_preserves_pattern_asset(tmp_path: Path) -> None:
    patterns = [_pattern(index) for index in range(80)]
    optimized = _encode(Image.new("RGB", (240, 200), "#6d597a"))
    runtime = FakePodRuntime(
        [_grid(patterns[index:index + 4]) for index in range(0, 80, 4)],
        optimized=optimized,
    )
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    service.worker.process_batch(batch["id"])
    before = service.get_batch(actor, batch["id"])["items"][0]

    service.optimize_scene(actor, batch["id"], before["id"], instruction="warmer daylight", enqueue=False)
    service.worker.optimize_scene(batch["id"], before["id"], "warmer daylight")
    after = service.get_batch(actor, batch["id"])["items"][0]

    assert len(runtime.optimization_requests) == 1
    assert after["scene_optimized"] is True
    assert after["status"] == "completed"
    assert after["pattern_preview_url"] == before["pattern_preview_url"]
    assert after["composite_preview_url"] != before["composite_preview_url"]
    service.close()
    runtime.close()


def test_completed_whole_style_can_be_regenerated_and_freezes_one_retry_plan(tmp_path: Path) -> None:
    patterns = [_pattern(index) for index in range(80)]
    replacement_grid = _grid([_pattern(index) for index in range(100, 104)])
    runtime = FakePodRuntime(
        [*[_grid(patterns[index:index + 4]) for index in range(0, 80, 4)], replacement_grid]
    )
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"])
    service.worker.process_batch(batch["id"])
    target_style = 2
    freezes_before = len(billing.freezes)

    regenerated = service.regenerate_style(
        actor,
        batch["id"],
        target_style,
        creative_prompt="smaller botanical elements",
        enqueue=False,
    )

    assert regenerated["style_index"] == target_style
    assert len(billing.freezes) == freezes_before + 1
    assert {item["status"] for item in regenerated["results"]} == {"generating_pattern"}
    service.close()
    runtime.close()


def test_batch_pause_cancel_resume_state_transitions(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    batch_id = batch["id"]

    # 运行中的批次可以请求暂停。
    assert service.repository.request_pause(batch_id) is True
    assert service.repository.get_batch_status(batch_id) == "pausing"
    # 工作线程在检查点确认后落入 paused，保留已入库进度并可继续。
    service.repository.mark_batch_paused(batch_id, "已暂停")
    assert service.repository.get_batch_status(batch_id) == "paused"
    assert service.repository.resume_paused_batch(batch_id) is True
    assert service.repository.get_batch_status(batch_id) == "queued"

    # 取消终态不可通过恢复继续。
    assert service.repository.request_cancel(batch_id) is True
    assert service.repository.get_batch_status(batch_id) == "cancelling"
    service.repository.mark_batch_cancelled(batch_id, "已取消")
    assert service.repository.get_batch_status(batch_id) == "cancelled"
    assert service.repository.resume_paused_batch(batch_id) is False

    service.close()
    runtime.close()


def test_pause_and_cancel_batch_service_guard_invalid_states(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    batch_id = batch["id"]

    assert service.pause_batch(actor, batch_id)["status"] == "pausing"
    # 未经继续落盘，仅 pausing 的批次不可继续。
    with pytest.raises(PodRepositoryError, match="仅已暂停的 POD 批次可以继续"):
        service.resume_batch(actor, batch_id)

    service.repository.mark_batch_paused(batch_id, "已暂停")
    # 已暂停批次可以直接取消，且会同步落盘为 cancelled 终态。
    assert service.cancel_batch(actor, batch_id)["status"] == "cancelled"
    assert service.repository.get_batch_status(batch_id) == "cancelled"

    service.close()
    runtime.close()


def test_cancel_batch_finishes_when_no_worker_is_running(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = PodCustomizationService(
        tmp_path / "workbench.sqlite3",
        tmp_path / "pod-assets",
        runtime,
        start_workers=False,
    )
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    cancelled = service.cancel_batch(actor, batch["id"])

    assert cancelled["status"] == "cancelled"
    assert service.repository.get_batch_status(batch["id"]) == "cancelled"

    service.close()
    runtime.close()


def test_cancel_batch_recovers_an_abandoned_cancelling_state(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = PodCustomizationService(
        tmp_path / "workbench.sqlite3",
        tmp_path / "pod-assets",
        runtime,
        start_workers=False,
    )
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    with service.repository._connect() as connection:
        connection.execute(
            """UPDATE pod_customization_style_grid_results
               SET status = 'completed', pattern_asset_id = 'pattern', composite_asset_id = 'composite'
               WHERE batch_id = ? AND style_index = 1""",
            (batch["id"],),
        )
        rows = connection.execute(
            """SELECT result_id, variant_index FROM pod_customization_style_grid_results
               WHERE batch_id = ? AND style_index = 1""",
            (batch["id"],),
        ).fetchall()
        connection.executemany(
            """INSERT INTO pod_customization_style_grid_publications
               (result_id, role, public_url, updated_at)
               VALUES (?, ?, ?, datetime('now'))""",
            [
                (row["result_id"], f"role-{row['variant_index']}", f"https://example.test/{row['variant_index']}")
                for row in rows
            ],
        )
    service.repository.claim_style_title(batch["id"], 1)
    assert service.repository.request_cancel(batch["id"]) is True

    cancelled = service.cancel_batch(actor, batch["id"])

    assert cancelled["status"] == "cancelled"
    assert service.repository.get_batch_status(batch["id"]) == "cancelled"
    assert cancelled["style_titles"][0]["status"] == "failed"

    service.close()
    runtime.close()


def test_resume_batch_creates_a_fresh_freeze_when_the_paused_run_is_already_settled(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    batch_id = batch["id"]

    service.repository.request_pause(batch_id)
    service.repository.mark_batch_paused(batch_id, "已暂停")
    # 暂停时原冻结已结算；继续必须为剩余工作创建一个新的冻结。
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_billing_runs SET status = 'settled' WHERE batch_id = ?",
            (batch_id,),
        )
    resumed = service.resume_batch(actor, batch_id)
    assert resumed["status"] in {"queued", "generating_patterns"}
    assert len(service.repository.list_pending_billing_runs(actor.workspace_id, actor.id)) == 1

    service.close()
    runtime.close()


def test_pause_drains_submitted_style_without_submitting_the_next_style(tmp_path: Path) -> None:
    runtime = BlockingListingRuntime([
        _grid([_pattern(index) for index in range(4)]),
        _grid([_pattern(index + 10) for index in range(4)]),
    ])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"], count=2), enqueue=False)

    future = service.worker.submit(batch["id"])
    assert runtime.first_request_started.wait(timeout=1)
    assert service.pause_batch(actor, batch["id"])["status"] == "pausing"
    runtime.allow_first_request_to_finish.set()
    future.result(timeout=2)

    stored = service.get_batch(actor, batch["id"])
    assert len(runtime.requests) == 1
    assert stored["status"] == "paused"
    assert stored["completed_count"] == 1
    assert stored["items"][4]["status"] == "queued"
    service.close()
    runtime.close()


def test_pause_settles_the_current_freeze_and_releases_unstarted_calls(tmp_path: Path) -> None:
    runtime = BlockingListingRuntime([
        _grid([_pattern(index) for index in range(4)]),
        _grid([_pattern(index + 10) for index in range(4)]),
    ])
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"], count=2), enqueue=False)

    future = service.worker.submit(batch["id"])
    assert runtime.first_request_started.wait(timeout=1)
    service.pause_batch(actor, batch["id"])
    runtime.allow_first_request_to_finish.set()
    future.result(timeout=2)

    assert len(billing.settlements) == 1
    _plan, outcomes = billing.settlements[0]
    assert any(item.feature == "pod.image" and item.status == "success" for item in outcomes)
    assert any(item.status == "no_return" for item in outcomes)
    assert service.get_batch(actor, batch["id"])["status"] == "paused"
    service.close()
    runtime.close()


def test_pause_before_provider_submit_keeps_the_image_call_planned(tmp_path: Path) -> None:
    runtime = BeforeSubmitListingRuntime([_grid([_pattern(index) for index in range(4)])])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)

    future = service.worker.submit(batch["id"])
    assert runtime.before_provider_submit.wait(timeout=1)
    assert service.pause_batch(actor, batch["id"])["status"] == "pausing"
    runtime.allow_provider_submit.set()
    future.result(timeout=2)

    stored = service.get_batch(actor, batch["id"])
    assert runtime.requests == []
    assert stored["status"] == "paused"
    with service.repository._connect() as connection:
        status = connection.execute(
            "SELECT status FROM pod_customization_generation_calls WHERE batch_id = ?",
            (batch["id"],),
        ).fetchone()[0]
    assert status == "queued"
    service.close()
    runtime.close()


def test_resume_after_pause_submits_only_the_remaining_style(tmp_path: Path) -> None:
    runtime = BlockingListingRuntime([
        _grid([_pattern(index) for index in range(4)]),
        _grid([_pattern(index + 10) for index in range(4)]),
    ])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"], count=2), enqueue=False)

    future = service.worker.submit(batch["id"])
    assert runtime.first_request_started.wait(timeout=1)
    service.pause_batch(actor, batch["id"])
    runtime.allow_first_request_to_finish.set()
    future.result(timeout=2)
    assert len(runtime.requests) == 1

    service.resume_batch(actor, batch["id"])
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        stored = service.get_batch(actor, batch["id"])
        if stored["status"] in {"completed", "partial_failure", "failed"}:
            break
        time.sleep(0.01)
    else:
        pytest.fail("resumed POD batch did not settle")

    assert stored["status"] == "completed"
    assert len(runtime.requests) == 2
    assert stored["completed_count"] == 2
    service.close()
    runtime.close()


class ConcurrencyTrackingRuntime(FakePodRuntime):
    """Tracks peak provider and publication concurrency for the streaming tests."""

    def __init__(self, grids: list[bytes | Exception], *, workers: int = 8, generation_pause: float = 0.0) -> None:
        super().__init__(grids)
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.executor = ThreadPoolExecutor(max_workers=max(16, int(workers) * 2), thread_name_prefix="test-pod-concurrent")
        self.config = SimpleNamespace(executor_workers=max(1, int(workers)))
        self.generation_pause = float(generation_pause)
        self._generation_lock = threading.Lock()
        self.generation_active = 0
        self.max_generation_active = 0

    def generate_listing_grid(self, request, *, grant=None, call_id="") -> GeneratedMedia:
        assert grant is not None and grant.provider_key("wuyin")
        with self._generation_lock:
            self.generation_active += 1
            self.max_generation_active = max(self.max_generation_active, self.generation_active)
        try:
            if self.generation_pause:
                time.sleep(self.generation_pause)
            return super().generate_listing_grid(request, grant=grant, call_id=call_id)
        finally:
            with self._generation_lock:
                self.generation_active -= 1


class PipelineProbeRuntime(ConcurrencyTrackingRuntime):
    """Returns the first grid immediately and holds the rest behind a gate."""

    def __init__(self, grids: list[bytes]) -> None:
        super().__init__(grids, workers=3)
        self.first_publish_started = threading.Event()
        self.hold_nonfirst_generations = threading.Event()
        self._generated = 0
        self._generated_lock = threading.Lock()

    def generate_listing_grid(self, request, *, grant=None, call_id="") -> GeneratedMedia:
        with self._generated_lock:
            self._generated += 1
            is_first = self._generated == 1
        if not is_first:
            assert self.hold_nonfirst_generations.wait(timeout=3)
        return super().generate_listing_grid(request, grant=grant, call_id=call_id)

    def split_listing_grid(self, media):
        self.first_publish_started.set()
        return super().split_listing_grid(media)


def _track_postprocess_concurrency(service: PodCustomizationService):
    """Wrap ``_process_style_grids`` to measure its peak concurrent invocations."""
    state = {"active": 0, "max": 0}
    lock = threading.Lock()
    original = service.worker._process_style_grids

    def tracked(batch_arg, grids, billing_run, **kwargs):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(0.004)
            return original(batch_arg, grids, billing_run, **kwargs)
        finally:
            with lock:
                state["active"] -= 1

    service.worker._process_style_grids = tracked
    return state


def test_four_grid_generation_and_postprocess_stay_within_image_workers(tmp_path: Path) -> None:
    patterns = [_pattern(index % 90) for index in range(160)]
    runtime = ConcurrencyTrackingRuntime(
        [_grid(patterns[index:index + 4]) for index in range(0, 160, 4)],
        workers=8,
        generation_pause=0.12,
    )
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=40)
    postprocess = _track_postprocess_concurrency(service)

    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 40
    assert runtime.max_generation_active <= 8
    assert postprocess["max"] <= 8
    assert runtime.max_generation_active > 1
    assert postprocess["max"] > 1
    service.close()
    runtime.close()


def test_postprocess_starts_immediately_after_first_grid_returns(tmp_path: Path) -> None:
    patterns = [_pattern(index) for index in range(12)]
    runtime = PipelineProbeRuntime([_grid(patterns[index:index + 4]) for index in range(0, 12, 4)])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=3)

    future = service.worker.submit(batch["id"])

    # 第一款返回后应立即开始发布，即使其余款式仍被挡在生图闸口之后。
    assert runtime.first_publish_started.wait(timeout=2)
    runtime.hold_nonfirst_generations.set()
    future.result(timeout=3)

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "completed"
    assert stored["completed_count"] == 3
    service.close()
    runtime.close()


def test_parallel_postprocess_failure_isolates_single_style(tmp_path: Path) -> None:
    patterns = [_pattern(index % 90) for index in range(44)]
    runtime = ConcurrencyTrackingRuntime(
        [_grid(patterns[index:index + 4]) for index in range(0, 44, 4)],
        workers=8,
        generation_pause=0.002,
    )
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = _create_batch(service, actor, template["id"], count=10)

    original = service.worker._process_style_grids

    def tracked(batch_arg, grids, billing_run, **kwargs):
        if grids[0][0]["style_index"] == 3:
            raise RuntimeError("COS publish failed")
        return original(batch_arg, grids, billing_run, **kwargs)

    service.worker._process_style_grids = tracked

    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "partial_failure"
    assert stored["completed_count"] == 9
    assert stored["failed_count"] == 1
    service.close()
    runtime.close()



# ---------------------------------------------------------------------------
# Task 2 — epoch fencing: stale worker writes must not mutate reaped batches
# ---------------------------------------------------------------------------

def test_stale_epoch_write_does_not_complete_item_after_reap(tmp_path: Path) -> None:
    """After reaping, the batch is terminal and the DB epoch has advanced."""
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, start_workers=False)
    actor = _actor()

    template = service.upload_template(actor, name="Stale test", filename="stale.png", content=_encode(_pattern(0)))
    batch = service.create_batch(
        actor,
        BatchCreate(
            template_id=template["id"],
            count=1,
            business_fields=BusinessFields(product_name="Test", product_category="test"),
            listing_fields=_listing_fields(
                name="SKU",
                declared_price=10.0,
                weight_g=100,
                length_cm=10,
                width_cm=10,
                height_cm=10,
                suggested_price_usd=15.0,
                category_name="Test",
            ),
        ),
        enqueue=False,
    )
    batch_id = batch["id"]

    # Claim epoch=1
    epoch1 = service.repository.claim_batch_with_epoch(batch_id)
    assert epoch1 == 1

    # Back-date last_progress_at so reap_stuck_batches(stale_after_seconds=0) picks it up.
    # The strict-less-than condition in the SQL means same-millisecond timestamps are excluded,
    # so we set a timestamp clearly in the past.
    import sqlite3 as _sqlite3
    with _sqlite3.connect(str(service.repository.database_path)) as _conn:
        _conn.execute(
            "UPDATE pod_customization_batches SET last_progress_at = '2000-01-01T00:00:00.000+00:00' WHERE batch_id = ?",
            (batch_id,),
        )

    # Reap advances epoch to 2 and marks batch terminal
    reaped = service.repository.reap_stuck_batches(stale_after_seconds=0)
    assert any(r["batch_id"] == batch_id for r in reaped)

    # Batch must be in a terminal state after reap
    status = service.repository.get_batch_status(batch_id)
    assert status in {"failed", "partial_failure"}, (
        f"Expected terminal status after reap, got {status!r}"
    )


def test_stale_worker_cannot_write_grid_or_title_after_reap(tmp_path: Path) -> None:
    """Every worker-owned result write is fenced after a batch is reaped."""
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, start_workers=False)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    batch_id = batch["id"]
    epoch = service.repository.claim_batch_with_epoch(batch_id)
    assert epoch == 1
    call = service.repository.get_or_create_generation_call(
        service.repository.get_batch_internal(batch_id),
        call_kind="initial",
        call_index=1,
    )

    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_batches SET last_progress_at = '2000-01-01T00:00:00.000+00:00' WHERE batch_id = ?",
            (batch_id,),
        )
    assert service.repository.reap_stuck_batches(stale_after_seconds=0)

    with pytest.raises(PodExecutionExpired):
        service.repository.finish_generation_call(
            call["call_id"], status="succeeded", execution_epoch=epoch
        )
    with pytest.raises(PodExecutionExpired):
        service.repository.finish_style_grid_result(
            service.repository.get_batch_internal(batch_id),
            style_index=1,
            variant_index=1,
            call_id=call["call_id"],
            status="completed",
            execution_epoch=epoch,
        )
    with pytest.raises(PodExecutionExpired):
        service.repository.fail_style_title(batch_id, 1, "stale", execution_epoch=epoch)


def test_reap_increments_epoch_so_current_epoch_differs(tmp_path: Path) -> None:
    """After reaping, execution_epoch in DB must be > the epoch the worker holds."""
    import sqlite3

    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, start_workers=False)
    actor = _actor()

    template = service.upload_template(actor, name="Epoch drift", filename="drift.png", content=_encode(_pattern(0)))
    batch = service.create_batch(
        actor,
        BatchCreate(
            template_id=template["id"],
            count=1,
            business_fields=BusinessFields(product_name="Test", product_category="test"),
            listing_fields=_listing_fields(
                name="SKU",
                declared_price=10.0,
                weight_g=100,
                length_cm=10,
                width_cm=10,
                height_cm=10,
                suggested_price_usd=15.0,
                category_name="Test",
            ),
        ),
        enqueue=False,
    )
    batch_id = batch["id"]

    worker_epoch = service.repository.claim_batch_with_epoch(batch_id)
    assert worker_epoch is not None

    reaped = service.repository.reap_stuck_batches(stale_after_seconds=0)
    assert any(r["batch_id"] == batch_id for r in reaped)

    # Read epoch directly from DB
    with sqlite3.connect(str(service.repository.database_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
    db_epoch = int(row["execution_epoch"])

    assert db_epoch > worker_epoch, (
        f"DB epoch ({db_epoch}) should exceed worker epoch ({worker_epoch}) after reap"
    )


def test_current_epoch_worker_can_still_complete_normally(tmp_path: Path) -> None:
    """A worker holding the current epoch must NOT be blocked from writing results."""
    import sqlite3

    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, start_workers=False)
    actor = _actor()

    template = service.upload_template(actor, name="Valid epoch", filename="valid.png", content=_encode(_pattern(0)))
    batch = service.create_batch(
        actor,
        BatchCreate(
            template_id=template["id"],
            count=1,
            business_fields=BusinessFields(product_name="Test", product_category="test"),
            listing_fields=_listing_fields(
                name="SKU",
                declared_price=10.0,
                weight_g=100,
                length_cm=10,
                width_cm=10,
                height_cm=10,
                suggested_price_usd=15.0,
                category_name="Test",
            ),
        ),
        enqueue=False,
    )
    batch_id = batch["id"]

    epoch = service.repository.claim_batch_with_epoch(batch_id)
    assert epoch is not None and epoch > 0

    # No reap — epoch in DB should match what we got from claim
    with sqlite3.connect(str(service.repository.database_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
    assert int(row["execution_epoch"]) == epoch
    assert service.repository.get_batch_status(batch_id) == "generating_patterns"


def test_progress_heartbeat_is_refreshed_for_active_batch(tmp_path: Path) -> None:
    import sqlite3

    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime, start_workers=False)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _batch_request_for_test(template["id"]), enqueue=False)
    epoch = service.repository.claim_batch_with_epoch(batch["id"])
    assert epoch is not None

    with sqlite3.connect(str(service.repository.database_path)) as conn:
        before = conn.execute(
            "SELECT last_progress_at FROM pod_customization_batches WHERE batch_id = ?",
            (batch["id"],),
        ).fetchone()[0]
    time.sleep(0.002)
    service.repository.touch_batch_progress(batch["id"], execution_epoch=epoch)
    with sqlite3.connect(str(service.repository.database_path)) as conn:
        after = conn.execute(
            "SELECT last_progress_at FROM pod_customization_batches WHERE batch_id = ?",
            (batch["id"],),
        ).fetchone()[0]

    assert after > before


def test_billing_run_rejects_remote_token_without_provider_key() -> None:
    plan = PodCallPlan.for_retry("direct-only", feature="pod.image")
    grant = PodExecutionGrant(
        "freeze-direct-only", 1, "2099-01-01T00:00:00Z", {}, remote_token="session-token"
    )
    run = PodBillingRun(_actor(), BillingCoordinator(), plan, grant)

    with pytest.raises(PodBillingAuthorizationRequired, match="unavailable"):
        run.start(plan.calls[0].call_id, "pod.image")


# ---------------------------------------------------------------------------
# Task 3 — deadline-aware waits: coordinator must exit on inactivity timeout
# ---------------------------------------------------------------------------

def test_coordinator_times_out_when_provider_never_returns(tmp_path: Path) -> None:
    """When all provider futures are permanently blocked, the batch must become terminal
    after the configured short inactivity timeout (not wait forever)."""
    from wh_local.modules.pod_customization import worker as worker_module

    original_timeout = worker_module.POD_PROGRESS_TIMEOUT_SECONDS
    original_poll = worker_module.POD_WAIT_POLL_SECONDS
    try:
        # Use a very short timeout so the test runs in reasonable time
        worker_module.POD_PROGRESS_TIMEOUT_SECONDS = 2
        worker_module.POD_WAIT_POLL_SECONDS = 0.1

        # BlockingListingRuntime holds the first request until released
        started = threading.Event()
        allow_finish = threading.Event()  # never set — provider hangs forever

        class HangingRuntime(ListingOnlyRuntime):
            def generate_listing_grid(self, request, *, grant=None, call_id="", on_start=None):
                started.set()
                # Block until the test releases — simulates hung provider
                allow_finish.wait(timeout=10)
                raise RuntimeError("provider was released after timeout")

        runtime = HangingRuntime([_grid([_pattern(i) for i in range(4)])])
        service = _service(tmp_path, runtime)
        actor = _actor()

        template = service.upload_template(actor, name="Timeout test", filename="to.png", content=_encode(_pattern(0)))
        batch = service.create_batch(
            actor,
            BatchCreate(
                template_id=template["id"],
                count=1,
                business_fields=BusinessFields(product_name="Timeout", product_category="test"),
                listing_fields=_listing_fields(
                    name="SKU",
                    declared_price=10.0,
                    weight_g=100,
                    length_cm=10,
                    width_cm=10,
                    height_cm=10,
                    suggested_price_usd=15.0,
                    category_name="Test",
                ),
            ),
        )
        batch_id = batch["id"]

        # Wait for provider to start then let timeout fire
        assert started.wait(timeout=5), "Provider call never started"

        # Wait for the batch to become terminal (timeout + processing headroom)
        deadline = __import__('time').monotonic() + 10
        while __import__('time').monotonic() < deadline:
            status = service.repository.get_batch_status(batch_id)
            if status in {"failed", "partial_failure"}:
                break
            __import__('time').sleep(0.2)
        else:
            allow_finish.set()
            raise AssertionError(f"Batch never became terminal after timeout; status={status!r}")

        allow_finish.set()
        final_status = service.repository.get_batch_status(batch_id)
        assert final_status in {"failed", "partial_failure"}, (
            f"Expected terminal status after timeout, got {final_status!r}"
        )
    finally:
        worker_module.POD_PROGRESS_TIMEOUT_SECONDS = original_timeout
        worker_module.POD_WAIT_POLL_SECONDS = original_poll
        service.close()


def test_progress_resets_deadline_when_styles_complete(tmp_path: Path) -> None:
    """When styles complete one-by-one, each completion resets the inactivity clock
    so a large batch is not reaped simply because it takes longer than the timeout."""
    from wh_local.modules.pod_customization import worker as worker_module

    original_timeout = worker_module.POD_PROGRESS_TIMEOUT_SECONDS
    original_poll = worker_module.POD_WAIT_POLL_SECONDS
    try:
        # Short timeout — if not reset on each completion, a 3-style batch would time out
        worker_module.POD_PROGRESS_TIMEOUT_SECONDS = 2
        worker_module.POD_WAIT_POLL_SECONDS = 0.1

        grid_bytes = _grid([_pattern(i) for i in range(4)])
        runtime = ListingOnlyRuntime([grid_bytes, grid_bytes, grid_bytes])
        service = _service(tmp_path, runtime)
        actor = _actor()

        template = service.upload_template(actor, name="Progress reset", filename="pr.png", content=_encode(_pattern(0)))
        batch = service.create_batch(
            actor,
            BatchCreate(
                template_id=template["id"],
                count=3,
                business_fields=BusinessFields(product_name="Progress", product_category="test"),
                listing_fields=_listing_fields(
                    name="SKU",
                    declared_price=10.0,
                    weight_g=100,
                    length_cm=10,
                    width_cm=10,
                    height_cm=10,
                    suggested_price_usd=15.0,
                    category_name="Test",
                ),
            ),
        )
        batch_id = batch["id"]

        # Wait for batch to reach a settled state
        deadline = __import__('time').monotonic() + 15
        while __import__('time').monotonic() < deadline:
            status = service.repository.get_batch_status(batch_id)
            if status in {"completed", "partial_failure", "failed"}:
                break
            __import__('time').sleep(0.2)
        else:
            raise AssertionError(f"Batch never settled; status={status!r}")

        final_status = service.repository.get_batch_status(batch_id)
        # All 3 grids were provided; batch should complete (not be reaped mid-flight)
        assert final_status in {"completed", "partial_failure"}, (
            f"Expected completed/partial_failure, got {final_status!r}. "
            "This may indicate the deadline was not reset on each completion."
        )
    finally:
        worker_module.POD_PROGRESS_TIMEOUT_SECONDS = original_timeout
        worker_module.POD_WAIT_POLL_SECONDS = original_poll
        service.close()


# ---------------------------------------------------------------------------
# 列式生成（两级批次）：4 款一组，组内 4 轮调用
# ---------------------------------------------------------------------------


def _column_batch_request(template_id: str) -> BatchCreate:
    return BatchCreate(
        template_id=template_id,
        count=4,
        prompt_version="v1",
        business_fields=BusinessFields(
            product_name="Botanical tote bag",
            product_category="女士手提包",
            design_theme="modern botanical",
            color_preferences=["鼠尾草绿", "奶油白", "黄铜金"],
        ),
        listing_fields=_listing_fields(),
        generation_layout="column_v1",
    )


def test_column_batch_generates_four_rounds_with_anchor_references(tmp_path: Path) -> None:
    round_grids = [
        _grid([_pattern(index + round_index * 10) for index in range(4)])
        for round_index in range(4)
    ]
    runtime = ListingOnlyRuntime(round_grids)
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    assert batch["generation_layout"] == "column_v1"
    assert batch["group_count"] == 1
    assert len(batch["groups"]) == 1
    assert {role: state for role, state in batch["groups"][0]["sheets"].items()} == {
        "lifestyle": "queued",
        "detail_a": "queued",
        "detail_b": "queued",
        "hero": "queued",
    }

    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "completed"
    assert all(item["status"] == "completed" for item in stored["items"])
    assert len(stored["items"]) == 16
    assert {item["variant_index"] for item in stored["items"]} == {1, 2, 3, 4}
    assert stored["groups"][0]["status"] == "completed"

    assert len(runtime.requests) == 4
    primary = runtime.requests[0]
    assert primary.template_image
    assert len(primary.reference_images) == 0
    derived = runtime.requests[1:]
    for request in derived:
        assert len(request.reference_images) == 4
        assert [image.role for image in request.reference_images] == [
            "anchor_1",
            "anchor_2",
            "anchor_3",
            "anchor_4",
        ]
        # 不再透传图床地址，统一传本地字节由 provider 自行处理。
        assert all(image.url == "" for image in request.reference_images)
        assert request.anchor_fallback is False

    assert billing.freezes[0].column_style_count == 4
    assert billing.freezes[0].product_batch_freeze_payload()["link_count"] == 1
    assert billing.freezes[0].product_batch_freeze_payload()["item_count"] == 4
    service.close()
    runtime.close()


def test_column_primary_failure_fails_the_whole_group_without_derived_calls(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([RuntimeError("primary attempt 1"), RuntimeError("primary attempt 2")])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    stored = service.get_batch(actor, batch["id"])
    assert stored["status"] == "failed"
    assert all(item["status"] == "failed" for item in stored["items"])
    # 第 1 轮两次尝试都失败 → 派生轮不启动。
    assert len(runtime.requests) == 2
    assert stored["groups"][0]["status"] == "failed"
    assert stored["groups"][0]["sheets"] == {
        "lifestyle": "failed",
        "detail_a": "failed",
        "detail_b": "failed",
        "hero": "failed",
    }
    service.close()
    runtime.close()


def test_column_resume_freezes_only_missing_roles(tmp_path: Path) -> None:
    """断点续跑只冻结缺失的「组 × 角色」，已完成轮次不再产生调用。"""
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)
    with service.repository._connect() as connection:
        group_id = connection.execute(
            "SELECT group_id FROM pod_customization_style_groups WHERE batch_id = ?",
            (batch["id"],),
        ).fetchone()["group_id"]
    service.repository.end_group_sheet(
        group_id, "lifestyle", status="completed", attempt=1
    )
    service.repository.end_group_sheet(
        group_id, "detail_a", status="completed", attempt=1
    )
    service.repository.set_group_status(
        group_id, "generating_derived", current_round="detail_a"
    )
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_batches SET status = 'paused' WHERE batch_id = ?",
            (batch["id"],),
        )

    stored = service.repository.get_batch_internal(batch["id"])
    run = service._freeze_paused_batch_remainder(actor, stored)

    call_ids = {call.call_id for call in run.plan.calls}
    assert f"{batch['id']}:group:1:role:detail_b:image:1" in call_ids
    assert f"{batch['id']}:group:1:role:detail_b:image:2" in call_ids
    assert f"{batch['id']}:group:1:role:hero:image:1" in call_ids
    assert f"{batch['id']}:group:1:role:lifestyle:image:1" not in call_ids
    assert f"{batch['id']}:group:1:role:detail_a:image:1" not in call_ids
    payload = run.plan.product_batch_freeze_payload()
    assert payload["link_count"] == 1
    assert payload["item_count"] == 4
    service.close()
    runtime.close()


def test_column_batch_rejects_single_style_and_completed_group_rerun(tmp_path: Path) -> None:
    """列式批次仍禁用单款重生成，且已完成组不允许批量重试。"""
    runtime = ListingOnlyRuntime([])
    service = _service(tmp_path, runtime)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_group_sheets SET status = 'completed' WHERE batch_id = ?",
            (batch["id"],),
        )
        connection.execute(
            "UPDATE pod_customization_style_groups SET status = 'completed' WHERE batch_id = ?",
            (batch["id"],),
        )
    service.repository.set_batch_status(batch["id"], "completed")

    with pytest.raises(PodRepositoryError) as single:
        service.regenerate_style(actor, batch["id"], 1, enqueue=False)
    assert single.value.status_code == 409

    with pytest.raises(PodRepositoryError) as batch_retry:
        service.retry_failed(
            actor,
            batch["id"],
            image_style_indices=[1],
            title_style_indices=[],
            enqueue=False,
        )
    assert batch_retry.value.status_code == 409
    service.close()
    runtime.close()


def test_column_batch_retries_failed_primary_group_end_to_end(tmp_path: Path) -> None:
    """主图轮失败的列式组支持按组重试：自动扩成整组 4 款、重跑 4 轮并正常结算计费。"""
    round_grids = [
        _grid([_pattern(index + round_index * 10) for index in range(4)])
        for round_index in range(4)
    ]
    runtime = ListingOnlyRuntime(
        [RuntimeError("primary attempt 1"), RuntimeError("primary attempt 2"), *round_grids]
    )
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])
    failed = service.get_batch(actor, batch["id"])
    assert failed["status"] == "failed"
    assert len(runtime.requests) == 2

    claimed = service.retry_failed(
        actor,
        batch["id"],
        image_style_indices=[1],
        title_style_indices=[],
        enqueue=False,
    )
    assert claimed["image_style_indices"] == [1, 2, 3, 4]
    assert claimed["submitted_image_style_count"] == 4
    assert len(billing.freezes) == 2
    retry_plan = billing.freezes[1]
    assert retry_plan.column_style_count == 4
    retry_call_ids = {call.call_id for call in retry_plan.calls}
    for role in ("lifestyle", "detail_a", "detail_b", "hero"):
        assert f"{batch['id']}:group:1:role:{role}:image:1" in retry_call_ids

    service.worker.process_batch_retry(batch["id"], (1, 2, 3, 4), ())
    recovered = service.get_batch(actor, batch["id"])
    assert recovered["status"] == "completed"
    assert recovered["groups"][0]["status"] == "completed"
    assert all(item["status"] == "completed" for item in recovered["items"])
    # 初次 2 次失败尝试 + 重试 4 轮成功。
    assert len(runtime.requests) == 6
    # 初次结算退款（no_return），重试主图成功后计费（success）。
    first_plan, first_outcomes = billing.settlements[0]
    retry_settled_plan, retry_outcomes = billing.settlements[1]
    first_subitems = {
        item["feature"]: item["status"]
        for item in first_plan.product_batch_settlement_payload(first_outcomes)["items"][0]["subitems"]
    }
    retry_subitems = {
        item["feature"]: item["status"]
        for item in retry_settled_plan.product_batch_settlement_payload(retry_outcomes)["items"][0]["subitems"]
    }
    assert first_subitems["four_grid"] == "no_return"
    assert retry_subitems["four_grid"] == "success"
    service.close()
    runtime.close()


def test_column_batch_retries_only_failed_derived_rounds_without_double_charging(tmp_path: Path) -> None:
    """主图与部分派生轮已完成时，列式重试保留已完成轮次、仅补失败派生轮，且不重复扣费。"""
    initial_grids = [
        _grid([_pattern(index + round_index * 10) for index in range(4)])
        for round_index in range(2)
    ]
    retry_grids = [
        _grid([_pattern(index + (round_index + 2) * 10) for index in range(4)])
        for round_index in range(2)
    ]
    # 第 1 轮主图成功、第 2 轮 detail_a 成功；detail_b 与 hero 各失败 2 次；重试时补齐两轮。
    runtime = ListingOnlyRuntime(
        [
            initial_grids[0],
            initial_grids[1],
            RuntimeError("detail_b attempt 1"),
            RuntimeError("detail_b attempt 2"),
            RuntimeError("hero attempt 1"),
            RuntimeError("hero attempt 2"),
            *retry_grids,
        ]
    )
    billing = BillingCoordinator()
    service = _service(tmp_path, runtime, billing)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])
    partial = service.get_batch(actor, batch["id"])
    assert partial["status"] == "failed"
    assert partial["groups"][0]["status"] == "partial_failure"
    assert partial["groups"][0]["sheets"] == {
        "lifestyle": "completed",
        "detail_a": "completed",
        "detail_b": "failed",
        "hero": "failed",
    }
    primary_urls_before = {
        item["style_index"]: item["public_url"]
        for item in partial["items"]
        if item["variant_index"] == 1
    }
    detail_a_urls_before = {
        item["style_index"]: item["public_url"]
        for item in partial["items"]
        if item["variant_index"] == 2
    }

    claimed = service.retry_failed(
        actor,
        batch["id"],
        image_style_indices=[1, 2, 3, 4],
        title_style_indices=[],
        enqueue=False,
    )
    assert claimed["image_style_indices"] == [1, 2, 3, 4]
    retry_plan = billing.freezes[1]
    retry_call_ids = {call.call_id for call in retry_plan.calls}
    assert f"{batch['id']}:group:1:role:detail_b:image:1" in retry_call_ids
    assert f"{batch['id']}:group:1:role:hero:image:1" in retry_call_ids
    assert f"{batch['id']}:group:1:role:lifestyle:image:1" not in retry_call_ids
    assert f"{batch['id']}:group:1:role:detail_a:image:1" not in retry_call_ids

    service.worker.process_batch_retry(batch["id"], (1, 2, 3, 4), ())
    recovered = service.get_batch(actor, batch["id"])
    assert recovered["status"] == "completed"
    assert recovered["groups"][0]["status"] == "completed"
    assert all(item["status"] == "completed" for item in recovered["items"])
    # 已完成的主图与细节 A 必须原样保留（URL 不变），仅发起 2 次补画请求。
    assert len(runtime.requests) == 8
    assert {
        item["style_index"]: item["public_url"]
        for item in recovered["items"]
        if item["variant_index"] == 1
    } == primary_urls_before
    assert {
        item["style_index"]: item["public_url"]
        for item in recovered["items"]
        if item["variant_index"] == 2
    } == detail_a_urls_before
    # 初次主图已扣费（success）；仅补派生轮的重试结算必须报 no_return，避免重复扣费。
    first_plan, first_outcomes = billing.settlements[0]
    retry_settled_plan, retry_outcomes = billing.settlements[1]
    first_subitems = {
        item["feature"]: item["status"]
        for item in first_plan.product_batch_settlement_payload(first_outcomes)["items"][0]["subitems"]
    }
    retry_subitems = {
        item["feature"]: item["status"]
        for item in retry_settled_plan.product_batch_settlement_payload(retry_outcomes)["items"][0]["subitems"]
    }
    assert first_subitems["four_grid"] == "success"
    assert retry_subitems["four_grid"] == "no_return"
    service.close()
    runtime.close()


def test_column_batch_allows_title_only_retry(tmp_path: Path) -> None:
    """列式批次的标题重试必须放行：只重置标题行，已完成的四张图不受影响。"""
    runtime = ListingOnlyRuntime([])
    titles = _RecordingTitleRuntime()
    service = _service(tmp_path, runtime, title_runtime=titles)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    with service.repository._connect() as connection:
        rows = connection.execute(
            "SELECT result_id, variant_index FROM pod_customization_style_grid_results "
            "WHERE batch_id = ? AND style_index = 1 ORDER BY variant_index",
            (batch["id"],),
        ).fetchall()
        for (result_id, _variant) in rows:
            connection.execute(
                "UPDATE pod_customization_style_grid_results SET status = 'completed' WHERE result_id = ?",
                (result_id,),
            )
            connection.execute(
                "INSERT INTO pod_customization_style_grid_publications "
                "(result_id, role, public_url, updated_at) VALUES (?, 'hero', ?, 'now')",
                (result_id, f"https://images.example.com/{result_id}.png"),
            )
        connection.execute(
            "UPDATE pod_customization_style_titles "
            "SET status = 'failed', style_task_id = 'style-task-1', error_message = 'bad title' "
            "WHERE batch_id = ? AND style_index = 1",
            (batch["id"],),
        )
        connection.execute(
            "UPDATE pod_customization_batches SET status = 'completed' WHERE batch_id = ?",
            (batch["id"],),
        )

    claimed = service.retry_failed(
        actor,
        batch["id"],
        image_style_indices=[],
        title_style_indices=[1],
        enqueue=False,
    )
    stored = service.get_batch(actor, batch["id"])

    assert claimed["title_style_indices"] == [1]
    assert stored["style_titles"][0]["status"] == "generating"
    assert stored["status"] == "generating_titles"
    # 图片已全部完成并发布，标题重试不应把它们重新排队。
    style_one = [item for item in stored["items"] if item["style_index"] == 1]
    assert len(style_one) == 4
    assert all(item["status"] == "completed" for item in style_one)
    service.close()
    runtime.close()


class _RecordingTitleRuntime:
    """只记录提交、不真正跑标题：用于校验 claim 时写进了非空 task id。"""

    def __init__(self) -> None:
        self.submitted: list[tuple[Any, ...]] = []

    def submit(self, function, *args, **kwargs) -> Future:
        self.submitted.append(args)
        future: Future = Future()
        future.set_result(None)
        return future


def test_column_titles_use_the_primary_sheet_as_style_task_id(tmp_path: Path) -> None:
    runtime = ListingOnlyRuntime([
        _grid([_pattern(index + round_index * 10) for index in range(4)])
        for round_index in range(4)
    ])
    titles = _RecordingTitleRuntime()
    service = _service(tmp_path, runtime, title_runtime=titles)
    actor = _actor()
    template = _ready_template(service, actor)
    batch = service.create_batch(actor, _column_batch_request(template["id"]), enqueue=False)

    service.worker.process_batch(batch["id"])

    with service.repository._connect() as connection:
        lifestyle_sheet_id = connection.execute(
            "SELECT sheet_id FROM pod_customization_group_sheets WHERE batch_id = ? AND role = 'lifestyle'",
            (batch["id"],),
        ).fetchone()["sheet_id"]
        rows = connection.execute(
            "SELECT style_index, status, style_task_id FROM pod_customization_style_titles WHERE batch_id = ? ORDER BY style_index",
            (batch["id"],),
        ).fetchall()

    assert len(titles.submitted) == 4
    assert [row["style_task_id"] for row in rows] == [lifestyle_sheet_id] * 4
    assert all(row["status"] == "generating" for row in rows)
    service.close()
    runtime.close()


# --------------------------------------------------------------------------- #
# 先写意图再冻结（Task 4）
# --------------------------------------------------------------------------- #


class _FreezeRejected(Exception):
    status_code = 400

    def __init__(self) -> None:
        super().__init__("units_mismatch")


class FlakyFreezeCoordinator(BillingCoordinator):
    """第一次冻结按给定异常失败，之后正常返回；用于验证意图行的重放。"""

    def __init__(self, error: Exception | None) -> None:
        super().__init__()
        self.error = error
        self.attempts = 0

    def freeze(self, _actor, plan):
        self.attempts += 1
        if self.error is not None:
            raise self.error
        self.freezes.append(plan)
        return PodExecutionGrant(
            plan.idempotency_key,
            1,
            "2099-01-01T00:00:00Z",
            {"wuyin": "test-wuyin-key", "ark": "test-ark-key"},
        )


def _intent_plan(action_id: str) -> PodCallPlan:
    return PodCallPlan.for_batch(action_id, style_count=1)


def test_freeze_rejection_keeps_intent_for_user_resend(tmp_path: Path) -> None:
    coordinator = FlakyFreezeCoordinator(_FreezeRejected())
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    plan = _intent_plan("intent-reject")

    with pytest.raises(_FreezeRejected):
        service._freeze_action(
            actor,
            plan,
            action_type="batch_initial",
            target_id="intent-reject",
            batch_id="intent-reject",
        )

    stored = service.repository.find_billing_run_by_action_key(plan.idempotency_key)
    assert stored is not None
    assert stored["status"] == "intent"
    assert stored["freeze_id"] is None
    assert stored["error_message"]
    # 冻结失败不再走「全 no_return 结算」补偿。
    assert coordinator.settlements == []

    # 用户重发：复用同一行同一键，冻结成功后转 authorized。
    coordinator.error = None
    service._freeze_action(
        actor,
        plan,
        action_type="batch_initial",
        target_id="intent-reject",
        batch_id="intent-reject",
    )

    refreshed = service.repository.find_billing_run_by_action_key(plan.idempotency_key)
    assert refreshed is not None
    assert refreshed["status"] == "authorized"
    assert refreshed["freeze_id"] == plan.idempotency_key
    assert coordinator.attempts == 2
    with service.repository._connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM pod_customization_billing_runs WHERE action_key = ?",
            (plan.idempotency_key,),
        ).fetchone()[0]
    assert count == 1
    service.close()


def test_freeze_success_but_attach_failure_leaves_intent_and_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = BillingCoordinator()
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    plan = _intent_plan("intent-attach")
    original = service.repository.attach_billing_freeze
    state = {"fail": True}

    def flaky_attach(*args, **kwargs):
        if state["fail"]:
            state["fail"] = False
            raise sqlite3.OperationalError("disk I/O error")
        return original(*args, **kwargs)

    monkeypatch.setattr(service.repository, "attach_billing_freeze", flaky_attach)

    with pytest.raises(sqlite3.OperationalError):
        service._freeze_action(
            actor,
            plan,
            action_type="batch_initial",
            target_id="intent-attach",
            batch_id="intent-attach",
        )

    stored = service.repository.find_billing_run_by_action_key(plan.idempotency_key)
    assert stored is not None
    assert stored["status"] == "intent"
    assert stored["freeze_id"] is None
    assert coordinator.settlements == []

    # 用同一 key 重放：变 authorized，且只产生一条账本行。
    service._freeze_action(
        actor,
        plan,
        action_type="batch_initial",
        target_id="intent-attach",
        batch_id="intent-attach",
    )
    refreshed = service.repository.find_billing_run_by_action_key(plan.idempotency_key)
    assert refreshed is not None
    assert refreshed["status"] == "authorized"
    assert refreshed["freeze_id"] == plan.idempotency_key
    assert len(coordinator.freezes) == 2
    with service.repository._connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM pod_customization_billing_runs WHERE action_key = ?",
            (plan.idempotency_key,),
        ).fetchone()[0]
    assert count == 1
    service.close()


# --------------------------------------------------------------------------- #
# 错误码分流、close 与时间口径（Task 5）
# --------------------------------------------------------------------------- #


class ReceiptCoordinator(BillingCoordinator):
    """可注入结算异常 / 探活结果 / 结算回执的协调器。"""

    def __init__(self, error=None, probe=None, receipt=None) -> None:
        super().__init__()
        self.error = error
        self.probe = probe or {}
        self.receipt = receipt

    def freeze(self, _actor, plan):
        self.freezes.append(plan)
        return PodExecutionGrant(
            plan.idempotency_key,
            1,
            "2099-01-01T00:00:00Z",
            {"wuyin": "test-wuyin-key", "ark": "test-ark-key"},
            snapshot={"link_prices": [45.0, 45.0]},
        )

    def settle(self, _actor, _grant, plan, outcomes):
        self.settlements.append((plan, tuple(outcomes)))
        if self.error is not None:
            raise self.error
        return self.receipt

    def close(self, _actor, _grant, plan, outcomes):
        self.settlements.append((plan, tuple(outcomes)))
        if self.error is not None:
            raise self.error
        return self.receipt

    def freeze_status(self, _actor, freeze_id):  # noqa: ARG002
        return self.probe


def _billing_error(message, *, status_code, code, retryable=False):
    from wh_local.modules.pod_customization.remote_billing import PodBillingRemoteError

    return PodBillingRemoteError(
        message, status_code=status_code, code=code, retryable=retryable
    )


def _run_by_key(service: PodCustomizationService, action_key: str):
    return service.repository.find_billing_run_by_action_key(action_key)


def test_settlement_400_becomes_anomaly_without_retry(tmp_path: Path) -> None:
    error = _billing_error("units_mismatch", status_code=400, code="units_mismatch")
    coordinator = ReceiptCoordinator(error=error)
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-400", 1)

    with pytest.raises(Exception):
        run.settle()

    stored = _run_by_key(service, run.action_key)
    assert stored["status"] == "anomaly"
    service.close()


def test_settlement_404_becomes_orphaned(tmp_path: Path) -> None:
    error = _billing_error("freeze not found", status_code=404, code="freeze_not_found")
    coordinator = ReceiptCoordinator(error=error)
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-404", 1)

    with pytest.raises(Exception):
        run.settle()

    assert _run_by_key(service, run.action_key)["status"] == "orphaned"
    service.close()


def test_settlement_429_stays_pending_for_retry(tmp_path: Path) -> None:
    error = _billing_error("rate limited", status_code=429, code="rate_limited", retryable=True)
    coordinator = ReceiptCoordinator(error=error)
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-429", 1)

    with pytest.raises(Exception):
        run.settle()

    stored = _run_by_key(service, run.action_key)
    assert stored["status"] == "settlement_pending"
    assert stored["error_message"]
    service.close()


def test_freeze_not_active_probe_released_marks_expired(tmp_path: Path) -> None:
    error = _billing_error(
        "freeze not active", status_code=409, code="freeze_not_active"
    )
    coordinator = ReceiptCoordinator(
        error=error,
        probe={
            "status": "released",
            "released_points": 45,
            "retained_points": 0,
            "release_reason": "ttl",
        },
    )
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-inactive-released", 1)

    with pytest.raises(Exception):
        run.settle()

    assert _run_by_key(service, run.action_key)["status"] == "expired_released"
    with service.repository._connect() as connection:
        row = connection.execute(
            "SELECT source, released_points, retained_points FROM "
            "pod_customization_billing_settlements WHERE freeze_id = ?",
            (run.grant.freeze_id,),
        ).fetchone()
    assert row is not None
    assert row["source"] == "ttl"
    assert row["released_points"] == 45
    service.close()


def test_freeze_not_active_probe_settled_closes_locally(tmp_path: Path) -> None:
    error = _billing_error(
        "freeze not active", status_code=409, code="freeze_not_active"
    )
    coordinator = ReceiptCoordinator(error=error, probe={"status": "settled"})
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-inactive-settled", 1)

    with pytest.raises(Exception):
        run.settle()

    assert _run_by_key(service, run.action_key)["status"] == "settled"
    service.close()


def test_idempotency_key_conflict_becomes_anomaly(tmp_path: Path) -> None:
    error = _billing_error(
        "key conflict", status_code=409, code="idempotency_key_conflict"
    )
    coordinator = ReceiptCoordinator(error=error)
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-key-conflict", 1)

    with pytest.raises(Exception):
        run.settle()

    assert _run_by_key(service, run.action_key)["status"] == "anomaly"
    service.close()


def _set_settle_deadline(service: PodCustomizationService, action_key: str, value: str) -> None:
    with service.repository._connect() as connection:
        connection.execute(
            "UPDATE pod_customization_billing_runs SET settle_deadline = ? WHERE action_key = ?",
            (value, action_key),
        )


def test_settle_sweep_waits_for_settle_deadline(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    coordinator = ReceiptCoordinator(receipt={"charged_points": 0, "refunded_points": 45})
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-deadline", 1)
    service.repository.mark_billing_pending(run.action_key, "")

    _set_settle_deadline(
        service,
        run.action_key,
        (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
    )
    assert service.settle_stuck_billing_runs() == 0
    assert _run_by_key(service, run.action_key)["status"] == "settlement_pending"

    _set_settle_deadline(
        service,
        run.action_key,
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    )
    assert service.settle_stuck_billing_runs() == 1
    assert _run_by_key(service, run.action_key)["status"] == "settled"
    service.close()


def test_started_outcome_is_closed_only_after_a_frozen_probe(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    coordinator = ReceiptCoordinator(probe={"status": "released"})
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-started", 1)
    first_call = run.plan.calls[0].call_id
    service.repository.start_billing_call(run.action_key, first_call, "pod.image")
    service.repository.mark_billing_pending(run.action_key, "")
    _set_settle_deadline(
        service,
        run.action_key,
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    )

    # 探活发现服务端已释放：不动 started，也不结算。
    assert service.settle_stuck_billing_runs() == 0
    assert _run_by_key(service, run.action_key)["status"] == "settlement_pending"

    # 只有服务端确实还是 frozen 才把 started 改写 no_return 并结算。
    coordinator.probe = {"status": "frozen"}
    assert service.settle_stuck_billing_runs() == 1
    stored = _run_by_key(service, run.action_key)
    assert stored["status"] == "settled"
    assert {outcome["status"] for outcome in stored["outcomes"]} == {"no_return"}
    service.close()


def test_close_billing_run_settles_and_blocks_later_settlement(tmp_path: Path) -> None:
    coordinator = ReceiptCoordinator(
        receipt={
            "settlement_id": "settle-close-1",
            "source": "close",
            "charged_points": 45,
            "refunded_points": 0,
            "rule_version": "v7",
            "links": [
                {
                    "link_idx": 0,
                    "unit_id": "style-0",
                    "status": "success",
                    "feature_status": {"image": "success", "title": "no_return"},
                    "charged_points": 45,
                    "refunded_points": 0,
                }
            ],
        }
    )
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-close", 1)

    payload = service.close_billing_run(actor, _run_by_key(service, run.action_key)["run_id"])

    assert payload["status"] == "settled"
    stored = _run_by_key(service, run.action_key)
    assert stored["status"] == "settled"
    assert stored["release_reason"] == "no_return_close"
    with service.repository._connect() as connection:
        settlement = connection.execute(
            "SELECT source, release_reason, charged_points FROM "
            "pod_customization_billing_settlements WHERE freeze_id = ?",
            (run.grant.freeze_id,),
        ).fetchone()
    assert settlement["source"] == "close"
    assert settlement["release_reason"] == "no_return_close"
    assert settlement["charged_points"] == 45

    # close 之后不可再结算。
    with pytest.raises(PodRepositoryError):
        run.settle()
    service.close()


def test_settlement_receipt_records_expected_and_items(tmp_path: Path) -> None:
    coordinator = ReceiptCoordinator(
        receipt={
            "settlement_id": "settle-1",
            "charged_points": 45,
            "refunded_points": 45,
            "rule_version": "v7",
            "links": [
                {
                    "link_idx": 0,
                    "unit_id": "style-0",
                    "status": "success",
                    "feature_status": {"image": "success", "title": "no_return"},
                    "charged_points": 45,
                    "refunded_points": 0,
                },
                {
                    "link_idx": 1,
                    "unit_id": "style-1",
                    "status": "no_return",
                    "charged_points": 0,
                    "refunded_points": 45,
                },
            ],
        }
    )
    service = _service(tmp_path, ListingOnlyRuntime([]), coordinator)
    actor = _actor()
    run = service._freeze_batch(actor, "b-receipt", 2)
    for call in run.plan.calls:
        run.record(
            call.call_id,
            call.feature,
            "success" if call.call_id.startswith("b-receipt:style:1:image:") else "no_return",
        )

    run.settle()

    with service.repository._connect() as connection:
        settlement = connection.execute(
            "SELECT expected_points, charged_points, refunded_points, rule_version "
            "FROM pod_customization_billing_settlements WHERE freeze_id = ?",
            (run.grant.freeze_id,),
        ).fetchone()
        items = connection.execute(
            "SELECT link_idx, unit_id, charged_points, refunded_points FROM "
            "pod_customization_billing_settlement_items ORDER BY link_idx"
        ).fetchall()
    # expected 只由冻结快照的 link_prices × 适配层判定得出。
    assert settlement["expected_points"] == 45.0
    assert settlement["charged_points"] == 45
    assert settlement["refunded_points"] == 45
    assert settlement["rule_version"] == "v7"
    assert [(row["link_idx"], row["unit_id"]) for row in items] == [
        (0, "style-0"),
        (1, "style-1"),
    ]
    service.close()
