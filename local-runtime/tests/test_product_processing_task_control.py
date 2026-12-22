from __future__ import annotations

import csv
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, update

from wh_local.modules.product_processing.infrastructure.orm import ProcessingTaskRow
from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.repository import ProductProcessingRepository
from wh_local.modules.product_processing.service import (
    ProductProcessingConflict,
    ProductProcessingService,
    _TaskControlStopped,
)
from wh_local.modules.product_processing import service as service_module


def _service(tmp_path: Path) -> ProductProcessingService:
    return ProductProcessingService(
        ProductProcessingRepository(create_database(f"sqlite:///{tmp_path / 'control.sqlite3'}")),
        ProductProcessingAssets(tmp_path / "assets"),
    )


def _draft(service: ProductProcessingService, title: str) -> dict[str, Any]:
    draft, _created = service.create_draft(
        {
            "source_type": "manual",
            "title": title,
            "image_url": "https://example.test/product.jpg",
        }
    )
    return draft


def _task_with_two_items(service: ProductProcessingService) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    draft_a = _draft(service, "control-product-a")
    draft_b = _draft(service, "control-product-b")
    task = service.repository.create_task(
        title="control-task",
        preflight_only=False,
        settings={
            "processing_scope": ["title"],
            "title_optimize": True,
            "async_mode": True,
            "_billing": {
                "account_id": "account-1",
                "source_ref": "task:control",
                "pricing_version": "v1",
            },
        },
        drafts=[draft_a, draft_b],
        idempotency_key=None,
    )
    return task, task["items"][0], task["items"][1]


def _task_with_two_items_in_workspace(
    service: ProductProcessingService, workspace_id: str
) -> dict[str, Any]:
    """在指定工作区建一个两件商品的任务（用于验证信标与轮询必须用同一个 workspace 键）。"""
    drafts: list[dict[str, Any]] = []
    for index in (1, 2):
        draft, _created = service.create_draft(
            {
                "source_type": "manual",
                "title": f"workspace-product-{index}",
                "image_url": "https://example.test/product.jpg",
            },
            workspace_id=workspace_id,
        )
        drafts.append(draft)
    return service.repository.create_task(
        title="workspace-task",
        preflight_only=False,
        settings={
            "processing_scope": ["title"],
            "title_optimize": True,
            "async_mode": True,
            "_billing": {
                "account_id": "account-1",
                "source_ref": "task:workspace",
                "pricing_version": "v1",
            },
        },
        drafts=drafts,
        idempotency_key=None,
        workspace_id=workspace_id,
    )


def test_raise_if_task_stopped_raises_when_paused_or_cancelled(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)

    # 正常运行/排队/终态：检查点不抛出
    service._raise_if_task_stopped(task["id"], "local")
    service.repository.set_task_status(task["id"], "running", "local")
    service._raise_if_task_stopped(task["id"], "local")
    service.repository.set_task_status(task["id"], "completed", "local")
    service._raise_if_task_stopped(task["id"], "local")

    # 暂停：检查点抛出（供 _process 捕获后跳过本条，等待断点续跑）
    service.repository.set_task_status(task["id"], "running", "local")
    service.pause_task(task["id"], "local")
    with pytest.raises(_TaskControlStopped) as paused_exc:
        service._raise_if_task_stopped(task["id"], "local")
    assert paused_exc.value.reason == "用户已暂停任务"

    # 取消：检查点同样抛出
    service.repository.set_task_status(task["id"], "running", "local")
    service.cancel_task(task["id"], "local")
    with pytest.raises(_TaskControlStopped) as cancelled_exc:
        service._raise_if_task_stopped(task["id"], "local")
    assert cancelled_exc.value.reason == "用户已取消任务"


def test_cancel_task_marks_pending_items_failed_and_task_cancelled(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)

    # 模拟 item_a 已完成、item_b 尚未开始
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"optimized_title": "done"},
        workspace_id="local",
    )
    service.repository.set_task_status(task["id"], "running", "local")

    response = service.cancel_task(task["id"], "local")
    assert response["task"]["status"] == "cancelled"

    final = service.repository.get_task(task["id"])
    assert final is not None and final["status"] == "cancelled"
    items = {int(item["item_id"]): item for item in final["items"]}
    # 已完成链接保持 completed；未处理链接标记为用户取消（终态、不可重试）
    assert items[int(item_a["item_id"])]["status"] == "completed"
    assert items[int(item_b["item_id"])]["status"] == "failed"
    assert items[int(item_b["item_id"])]["reason"] == "用户已取消任务"
    result = items[int(item_b["item_id"])]["result"] or {}
    assert result.get("failure_class") == "task_control"
    assert result.get("retryable") is False
    assert result.get("error_type") == "task_cancelled"


def test_cancel_task_is_idempotent_on_terminal_task(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.cancel_task(task["id"], "local")
    second = service.cancel_task(task["id"], "local")
    assert second["task"]["status"] == "cancelled"
    assert "无需取消" in second["message"]


def test_finalize_paused_successes_cancels_remainder_and_previews_only_success(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={
            "product_draft_id": item_a["product_draft_id"],
            "optimized_title": "successful product",
        },
        workspace_id="local",
    )
    service.repository.set_task_status(task["id"], "paused", "local")

    response = service.finalize_paused_successes(task["id"], "local")
    preview = service.task_preview(task["id"], workspace_id="local")

    assert response["task"]["status"] == "cancelled"
    assert response["success_count"] == 1
    assert "永久取消" in response["message"]
    final_items = {int(item["item_id"]): item for item in response["items"]}
    assert final_items[int(item_b["item_id"])]["status"] == "failed"
    assert preview["item_count"] == 1
    assert preview["items"][0]["item_id"] == item_a["item_id"]
    assert preview["items"][0]["status"] == "completed"


def test_finalize_paused_successes_requires_exportable_success(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "paused", "local")

    with pytest.raises(ProductProcessingConflict, match="没有可预检并导出"):
        service.finalize_paused_successes(task["id"], "local")

    assert service.repository.get_task(task["id"])["status"] == "paused"


def test_cancelled_task_rejects_late_item_progress(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, item_a, _b = _task_with_two_items(service)
    service.cancel_task(task["id"], "local")

    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"optimized_title": "late AI result"},
        workspace_id="local",
    )

    final = service.repository.get_task(task["id"])
    assert final is not None and final["status"] == "cancelled"
    items = {int(item["item_id"]): item for item in final["items"]}
    assert items[int(item_a["item_id"])]["status"] == "failed"


@pytest.mark.parametrize("include_late_results", [False, True])
def test_cancelled_task_rejects_late_finish_without_changing_outputs(
    tmp_path: Path, include_late_results: bool
) -> None:
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.finish_task(
        task["id"],
        [{"item_id": item_a["item_id"], "status": "completed", "result": {"marker": "kept"}}],
        output_file="original.xlsx",
        error_report_file="original.csv",
        video_manifest_file="original.json",
    )
    service.repository.update_item_progress(task["id"], item_b["item_id"], status="running")
    cancelled = service.repository.mark_task_cancelled(task["id"])
    late_results = [
        {
            "item_id": item["item_id"],
            "status": "completed",
            "reason": "late completion",
            "title": "late title",
            "skc": "late skc",
            "spu": "late spu",
            "image_url": "https://example.test/late.jpg",
            "result": {"optimized_title": "late result"},
        }
        for item in (item_a, item_b)
    ] if include_late_results else []

    finished = service.repository.finish_task(
        task["id"],
        late_results,
        output_file="late.xlsx",
        error_report_file="late.csv",
        video_manifest_file="late.json",
    )

    assert finished == cancelled
    assert service.repository.get_task(task["id"]) == cancelled
    assert cancelled["status"] == "cancelled"
    assert cancelled["success_count"] == 1
    assert cancelled["failed_count"] == 1


def test_finish_waits_for_cancellation_transaction_before_reading_task(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, item_a, _item_b = _task_with_two_items(service)
    database = service.repository.database
    finish_write = Event()

    def before_execute(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if statement.lstrip().upper().startswith("UPDATE PRODUCT_PROCESSING_TASKS"):
            finish_write.set()

    def finish() -> dict[str, Any]:
        return service.repository.finish_task(
            task["id"],
            [{"item_id": item_a["item_id"], "status": "completed", "result": {"late": True}}],
            output_file="late.xlsx",
            error_report_file="late.csv",
            video_manifest_file="late.json",
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with database.sessions.begin() as session:
                session.execute(
                    update(ProcessingTaskRow)
                    .where(ProcessingTaskRow.id == task["id"])
                    .values(status="cancelled", updated_at="cancelled-at")
                )
                event.listen(database.engine, "before_cursor_execute", before_execute)
                future = pool.submit(finish)
                assert finish_write.wait(timeout=10)
            finished = future.result(timeout=10)
        finally:
            event.remove(database.engine, "before_cursor_execute", before_execute)

    assert finished == {**task, "status": "cancelled", "updated_at": "cancelled-at"}
    assert service.repository.get_task(task["id"]) == finished


def test_pause_does_not_mark_items_failed(tmp_path: Path) -> None:
    """暂停保留未处理项为 pending/running，供 resume 断点续跑（与取消不同）。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")

    service.pause_task(task["id"], "local")

    final = service.repository.get_task(task["id"])
    assert final is not None and final["status"] == "paused"
    assert all(
        item["status"] in {"pending", "running"} for item in final["items"]
    )


def test_pause_does_not_move_terminal_items_back_to_paused(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    for item in (item_a, item_b):
        service.repository.update_item_progress(
            task["id"],
            int(item["item_id"]),
            status="completed",
            result={"product_draft_id": item["product_draft_id"], "optimized_title": "done"},
            workspace_id="local",
        )
    service.repository.set_task_status(task["id"], "running", "local")

    response = service.pause_task(task["id"], "local")

    assert response["task"]["status"] == "running"
    assert "正在生成导出文件" in response["message"]
    assert service.repository.get_task(task["id"])["status"] == "running"


def test_pause_transition_cannot_regress_completed_task(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "completed", "local")

    changed = service.repository.pause_task_execution(task["id"], "local")

    assert changed is False
    assert service.repository.get_task(task["id"])["status"] == "completed"


def test_sweep_does_not_pause_running_task_without_page_leave(tmp_path: Path) -> None:
    """页面没发离开信标就不许暂停——哪怕已经很久没有轮询。

    背景（2026-10-15）：此前按「多久没心跳」猜用户走了（90/180 秒），页面被浏览器冻结、
    整机休眠时定时器根本不跑，正在跑的任务就这样被误停。现在只认真实事件（pagehide 信标）。
    """
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    # 心跳停在很久以前（标签被冻结、电脑睡了一觉都可能长这样）
    service._task_last_seen[("local", task["id"])] = time.monotonic() - 10_000.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"


def test_sweep_pauses_task_after_page_leave_without_new_polling(tmp_path: Path) -> None:
    """页面关闭信标送达、之后半小时都没人再看 → 暂停（与手动暂停同语义，可从历史记录继续）。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    # 时间线：2000 秒前最后轮询 → 1900 秒前关掉页面 → 之后没人再看（静默已超过半小时阈值）
    service._task_last_seen[("local", task["id"])] = time.monotonic() - 2000.0
    service.mark_task_left(task["id"], "local")
    service._task_left_keys[("local", task["id"])] = time.monotonic() - 1900.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "paused"
    assert ("local", task["id"]) not in service._task_left_keys
    assert ("local", task["id"]) not in service._task_last_seen


def test_page_leave_defers_while_polling_continues(tmp_path: Path) -> None:
    """离开信标发出后页面还在轮询（刷新/重开刚开始）→ 这一轮不暂停，标记先留着。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    service._task_last_seen[("local", task["id"])] = time.monotonic() - 5.0
    service.mark_task_left(task["id"], "local")

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"
    assert ("local", task["id"]) in service._task_left_keys


def test_page_leave_is_revoked_by_ongoing_polling(tmp_path: Path) -> None:
    """离开之后还有轮询＝刷新/重开/另一个页签还在看 → 撤销这次离开。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    now = time.monotonic()
    service._task_last_seen[("local", task["id"])] = now - 2000.0
    with service._task_left_lock:
        service._task_left_keys[("local", task["id"])] = now - 1900.0

    # 刷新后的页面从半小时前一直轮询到现在
    service._touch_task_heartbeat(task["id"], "local")

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"
    assert ("local", task["id"]) not in service._task_left_keys


def test_single_in_flight_poll_does_not_revoke_page_leave(tmp_path: Path) -> None:
    """关页面瞬间在途的那一次轮询不算「页面回来了」——否则关了页面任务会一直跑下去。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    now = time.monotonic()
    # 时间线：2000 秒前关掉页面；关页面瞬间那一次在途请求 1995 秒前被服务端处理，
    # 之后再没有任何轮询（静默 1995 秒，超过半小时阈值）→ 该暂停
    with service._task_left_lock:
        service._task_left_keys[("local", task["id"])] = now - 2000.0
    service._task_last_seen[("local", task["id"])] = now - 1995.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "paused"


def test_throttled_polling_keeps_task_running_after_page_leave(tmp_path: Path) -> None:
    """隐藏页被浏览器节流到「约 1 分钟一次」也算还在看：刷新后切到后台不该被误停。

    阈值必须盖住节流节奏（Chrome/Edge 隐藏满 5 分钟后定时器约 1 分钟一次），
    否则「刷新一下、切去别的窗口」就会把任务停掉 —— 正是这轮要消灭的那类误停。
    """
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    now = time.monotonic()
    with service._task_left_lock:
        service._task_left_keys[("local", task["id"])] = now - 300.0
    # 被节流：最近一次轮询是 70 秒前（> 节流节奏，但仍在静默阈值之内）
    service._task_last_seen[("local", task["id"])] = now - 70.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"


def test_sweep_skips_round_after_process_was_suspended(tmp_path: Path) -> None:
    """整机休眠唤醒那一轮不判：进程自己也被冻住了，期间的「静默」不算页面离开。

    否则「刷新一下页面、合上盖子走人」会在醒来瞬间被判成页面已离开而误停；醒来后页面
    会立刻恢复轮询，下一轮按新时间线判断（并有轮询就撤销这次离开）。
    """
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service.repository.set_task_status(task["id"], "running", "local")
    now = time.monotonic()
    with service._task_left_lock:
        service._task_left_keys[("local", task["id"])] = now - 4000.0
    service._task_last_seen[("local", task["id"])] = now - 3900.0
    # 上一轮清扫是一小时前：本进程自己刚被冻过（休眠/挂起）
    service._last_sweep_at = now - 3600.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"

    # 醒来后页面恢复轮询 → 下一轮撤销这次离开
    service._touch_task_heartbeat(task["id"], "local")
    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"
    assert ("local", task["id"]) not in service._task_left_keys


def test_leave_sweep_yields_while_workspace_is_exiting(tmp_path: Path) -> None:
    """工作台正在退出时任务级暂停让位：退出流程负责「取消 + 50% 结算」，不许抢。

    否则「关掉整个工作台」这一个动作会时而记成暂停（可继续、未完成全退）、时而记成取消
    （按冻结积分 50% 收费）——计费口径随两条路谁先跑而变，这正是要避免的。
    """
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    task_id = int(task["id"])
    service.repository.set_task_status(task_id, "running", "local")
    now = time.monotonic()
    with service._task_left_lock:
        service._task_left_keys[("local", task_id)] = now - 1900.0
    service._task_last_seen[("local", task_id)] = now - 2000.0

    service.set_shutdown_probe(lambda: True)
    service._sweep_departed_tasks_once()
    assert service.repository.get_task(task_id)["status"] == "running"

    # 退出被取消（例如刷新回来的心跳）→ 该暂停照旧
    service.set_shutdown_probe(lambda: False)
    service._sweep_departed_tasks_once()
    assert service.repository.get_task(task_id)["status"] == "paused"


def test_leave_quiet_threshold_stays_above_runtime_exit_grace() -> None:
    """兜底断言：静默阈值不小于 30 分钟（安全网），且大于退出宽限（默认 60 秒）。

    2026-10-15 产品口径：关掉页面不等于想停任务——「关页面暂停」是安全网而不是即时停止
    （真想立刻停用「暂停 / 取消」，关掉整个工作台走退出流程）。阈值不许被调回「几分钟级」。
    真正的先后由 set_shutdown_probe/is_exiting 保证（工作台一进入退出流程，任务级暂停就
    整轮跳过）；这条只是防止有人把它调到「暂停比退出还早」这种配置——那样在默认参数下
    也会出现两条路同时想接管同一个任务的窗口。
    """
    assert service_module._TASK_LEAVE_QUIET_SECONDS >= 1800.0
    assert service_module._TASK_LEAVE_QUIET_SECONDS > service_module._RUNTIME_EXIT_GRACE_SECONDS
    # 留出清扫间隔的余量，别贴着边界。
    assert (
        service_module._TASK_LEAVE_QUIET_SECONDS
        >= service_module._RUNTIME_EXIT_GRACE_SECONDS + service_module._TASK_AUTO_PAUSE_SWEEP_SECONDS * 2
    )


def test_page_leave_does_not_pause_task_during_export_finalization(
    tmp_path: Path,
) -> None:
    """商品已全部终态、只剩本地收尾时即使页面离开也不暂停：否则会卡在 99% 并阻断预检/导出。"""
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    for item in (item_a, item_b):
        service.repository.update_item_progress(
            task["id"],
            int(item["item_id"]),
            status="completed",
            result={"product_draft_id": item["product_draft_id"], "optimized_title": "done"},
            workspace_id="local",
        )
    service.repository.set_task_status(task["id"], "running", "local")
    service._task_last_seen[("local", task["id"])] = time.monotonic() - 2000.0
    service.mark_task_left(task["id"], "local")
    service._task_left_keys[("local", task["id"])] = time.monotonic() - 1900.0

    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task["id"])["status"] == "running"


def test_sweep_prunes_expired_heartbeat_records(tmp_path: Path) -> None:
    """心跳记录只服务于「离开之后有没有人回来」：过期即弃，避免长会话里无限增长。"""
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    service._task_last_seen[("local", task["id"])] = time.monotonic() - 7200.0

    service._sweep_departed_tasks_once()

    assert ("local", task["id"]) not in service._task_last_seen


def test_leave_marker_and_heartbeat_share_the_same_workspace_key(tmp_path: Path) -> None:
    """信标与轮询必须落在同一个 (workspace, task) 键上，否则「页面开着也会被暂停」。

    前端两处用的是同一个值（轮询走 X-Workspace-ID 请求头、信标走 workspace 查询参数），
    后端两条路都经 _workspace() 归一。这里用**非默认** workspace 钉死：任何一边用了别的
    键，撤销就失效、任务会被误停 —— 下面第二个任务就是这个反例（证明用例是有效的）。
    """
    service = _service(tmp_path)
    task = _task_with_two_items_in_workspace(service, "default")
    task_id = int(task["id"])
    service.repository.set_task_status(task_id, "running", "default")
    now = time.monotonic()
    with service._task_left_lock:
        service._task_left_keys[("default", task_id)] = now - 1900.0
    service._task_last_seen[("default", task_id)] = now - 2000.0

    # 页面重新开始轮询：task_outputs 落心跳用的键必须与信标一致
    service.task_outputs(task_id, workspace_id="default")
    service._sweep_departed_tasks_once()

    assert service.repository.get_task(task_id, "default")["status"] == "running"
    assert ("default", task_id) not in service._task_left_keys

    # 反例：心跳落在别的工作区 → 撤销不了 → 被判静默而暂停
    other = _task_with_two_items_in_workspace(service, "default")
    other_id = int(other["id"])
    service.repository.set_task_status(other_id, "running", "default")
    with service._task_left_lock:
        service._task_left_keys[("default", other_id)] = now - 300.0
    service._touch_task_heartbeat(other_id, "local")
    service._sweep_departed_tasks_once()

    assert service.repository.get_task(other_id, "default")["status"] == "paused"


def test_leave_beacon_is_ignored_for_unknown_or_mismatched_workspace(tmp_path: Path) -> None:
    """无效信标必须是空操作：任务不存在 / 工作区不匹配时不许留下标记。

    信标地址写死在前端、参数不做鉴权；若照记，就会留下一个「没有对应心跳」的标记，
    让页面开着也被判成静默而误停。宁可不暂停，也不接受无效信标。
    """
    service = _service(tmp_path)
    task = _task_with_two_items_in_workspace(service, "default")
    task_id = int(task["id"])

    service.mark_task_left(task_id, "default")
    assert ("default", task_id) in service._task_left_keys

    service.mark_task_left(task_id, "local")
    assert ("local", task_id) not in service._task_left_keys

    service.mark_task_left(999999, "default")
    assert ("default", 999999) not in service._task_left_keys


def test_task_leave_route_reads_workspace_query_param(tmp_path: Path) -> None:
    """leave 路由必须真的读 workspace 查询参数：参数名对不上会静默退回 local。

    前端信标把任务所在工作区放在查询串里（sendBeacon 带不了自定义头）。这里用「只有空白
    字符的 workspace」逼后端报 400 —— 参数被忽略时不会报错，用例就会失败。
    """
    from fastapi.testclient import TestClient

    from wh_local.app.main import create_app

    client = TestClient(create_app(tmp_path / "workbench.sqlite3"))

    blank = client.post("/api/product-processing/tasks/999999/leave?workspace=%20")
    ok = client.post("/api/product-processing/tasks/999999/leave?workspace=default")

    assert blank.status_code == 400
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}


def test_task_leave_beacon_route_is_reachable(tmp_path: Path) -> None:
    """前端 pagehide 的信标地址（写死在 ProductProcessingTaskPage 里）必须真的能通。

    路径一旦对不上，「关掉页面就暂停」会静默失效（信标打空、任务继续跑），界面上看不出来。
    同时锁定语义：任务号不存在也返回 ok —— 信标是尽力而为的，任何时候都不许抛错。
    """
    from fastapi.testclient import TestClient

    from wh_local.app.main import create_app

    client = TestClient(create_app(tmp_path / "workbench.sqlite3"))

    response = client.post("/api/product-processing/tasks/999999/leave?workspace=local")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_execute_finishes_export_when_pause_lands_after_last_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    for item in (item_a, item_b):
        service.repository.update_item_progress(
            task["id"],
            int(item["item_id"]),
            status="completed",
            result={"product_draft_id": item["product_draft_id"], "optimized_title": "done"},
            workspace_id="local",
        )

    original_claim = service.repository.claim_task_execution

    def claim_then_pause(task_id: int, workspace_id: str = "local") -> bool:
        claimed = original_claim(task_id, workspace_id)
        assert claimed is True
        assert service.repository.pause_task_execution(task_id, workspace_id) is True
        return True

    monkeypatch.setattr(service.repository, "claim_task_execution", claim_then_pause)

    final = service._execute_task_impl(task["id"], "local")

    assert final["status"] == "completed"
    assert Path(final["output_file"]).is_file()
    assert Path(final["error_report_file"]).is_file()


def test_execute_keeps_failures_persisted_before_resume_in_error_report(tmp_path: Path) -> None:
    service = _service(tmp_path)
    draft_a = _draft(service, "resume-success")
    draft_b = _draft(service, "resume-failure")
    task = service.repository.create_task(
        title="resume-output-task",
        preflight_only=True,
        settings={"processing_scope": ["title"], "async_mode": False},
        drafts=[draft_a, draft_b],
        idempotency_key=None,
    )
    item_a, item_b = task["items"]
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"product_draft_id": item_a["product_draft_id"], "optimized_title": "done"},
        workspace_id="local",
    )
    service.repository.update_item_progress(
        task["id"],
        int(item_b["item_id"]),
        status="failed",
        reason="暂停前已经失败",
        result={"failure_class": "business_non_retryable", "retryable": False},
        workspace_id="local",
    )

    final = service._execute_task_impl(task["id"], "local")

    with Path(final["error_report_file"]).open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["item_id"] == str(item_b["item_id"])
    assert rows[0]["reason"] == "暂停前已经失败"


def test_task_outputs_touches_heartbeat(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task, _a, _b = _task_with_two_items(service)
    assert ("local", task["id"]) not in service._task_last_seen

    service.task_outputs(task["id"], workspace_id="local")

    assert ("local", task["id"]) in service._task_last_seen


def test_finish_task_keeps_paused_when_items_still_unfinished(tmp_path: Path) -> None:
    """收尾竞态防御（2026-10-14）：仍有未处理条目时 finish_task 不得判「完成」。

    历史线上实例：55 条任务被收尾竞态判 completed，仅处理 27 条，剩余条目
    在 UI 上完全消失。pending/running 不计失败（failed_count==0）正是缺口。
    """
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"optimized_title": "done"},
        workspace_id="local",
    )
    service.repository.set_task_status(task["id"], "running", "local")

    finished = service.repository.finish_task(
        task["id"],
        [],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="local",
    )

    assert finished is not None and finished["status"] == "paused"
    items = {int(item["item_id"]): item for item in finished["items"]}
    assert items[int(item_b["item_id"])]["status"] == "pending"


def test_finish_task_marks_completed_only_when_all_items_terminal(tmp_path: Path) -> None:
    """正常路径保护：全部条目终态时 finish_task 仍应判「完成」。"""
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    for item in (item_a, item_b):
        service.repository.update_item_progress(
            task["id"],
            int(item["item_id"]),
            status="completed",
            result={"optimized_title": "done"},
            workspace_id="local",
        )
    service.repository.set_task_status(task["id"], "running", "local")

    finished = service.repository.finish_task(
        task["id"],
        [],
        output_file="",
        error_report_file="",
        video_manifest_file="",
        workspace_id="local",
    )

    assert finished is not None and finished["status"] == "completed"


def test_execute_task_impl_falls_back_to_paused_when_items_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """收尾竞态防御：worker 收尾读到 running 但仍有未处理条目 → 回退暂停。

    模拟「暂停 → 立刻继续」竞态：旧 worker 收尾时任务状态已被 resume 改写，
    处理函数本轮不再产出终态（返回 None），未处理条目留在库中。
    """
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"optimized_title": "done"},
        workspace_id="local",
    )
    # 处理函数返回 None：条目保持未终态（等同竞态窗口内的中断）
    monkeypatch.setattr(service, "_process_one", lambda *args, **kwargs: None)

    final = service._execute_task_impl(task["id"], "local")

    assert final["status"] == "paused"
    items = {int(item["item_id"]): item for item in final["items"]}
    assert items[int(item_b["item_id"])]["status"] in {"pending", "running"}
    assert items[int(item_a["item_id"])]["status"] == "completed"


def test_execute_task_impl_completes_when_all_items_reach_terminal(tmp_path: Path) -> None:
    """正常路径保护：条目全部终态时收尾仍判「完成」。"""
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    for item in (item_a, item_b):
        service.repository.update_item_progress(
            task["id"],
            int(item["item_id"]),
            status="completed",
            result={"optimized_title": "done"},
            workspace_id="local",
        )

    final = service._execute_task_impl(task["id"], "local")

    assert final["status"] == "completed"


def test_heal_terminal_orphan_items_marks_failed_and_releases_drafts(tmp_path: Path) -> None:
    """孤儿项自愈：终态任务残留 pending 项 → 标失败 + 草稿回草稿池 + 计数同步。"""
    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.update_item_progress(
        task["id"],
        int(item_a["item_id"]),
        status="completed",
        result={"optimized_title": "done"},
        workspace_id="local",
    )
    # 复刻历史竞态产物：任务被判 completed，但 item_b 从未处理；草稿卡 processing
    service.repository.set_task_status(task["id"], "completed", "local")
    draft_b_id = int(item_b["product_draft_id"])
    service.repository.mark_drafts_status([draft_b_id], "processing", workspace_id="local")

    orphans = service.repository.terminal_tasks_with_unfinished_items()
    assert any(int(t["id"]) == int(task["id"]) for t in orphans)

    healed = service.repository.heal_terminal_orphan_items(task["id"], "local")
    assert healed == 1

    final = service.repository.get_task(task["id"], "local")
    items = {int(item["item_id"]): item for item in final["items"]}
    healed_item = items[int(item_b["item_id"])]
    assert healed_item["status"] == "failed"
    assert healed_item["reason"] == "任务已结束时仍未处理，已自动终止"
    assert (healed_item["result"] or {}).get("failure_class") == "task_control"
    assert final["success_count"] == 1
    assert final["failed_count"] == 1
    # 任务状态保持原有终态，不被自愈改动
    assert final["status"] == "completed"

    drafts = service.repository.get_drafts([draft_b_id], workspace_id="local")
    assert drafts and drafts[0]["status"] == "draft"


@pytest.mark.parametrize("preserve", [False, True])
@pytest.mark.parametrize("pending_status", ["pending", "running"])
def test_execute_budget_reset_only_targets_current_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preserve: bool, pending_status: str
) -> None:
    from wh_local.modules.product_processing.domain import image_budget

    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    service.repository.update_item_progress(
        task["id"], int(item_a["item_id"]), status="completed",
        result={"optimized_title": "done"}, workspace_id="local",
    )
    service.repository.update_item_progress(
        task["id"], int(item_b["item_id"]), status=pending_status, workspace_id="local",
    )
    draft_ids = [int(item["product_draft_id"]) for item in (item_a, item_b)]
    image_budget.reset_budget(task["id"], draft_ids)
    budgets = [image_budget.budget_for(task["id"], draft_id) for draft_id in draft_ids]
    for budget in budgets:
        assert budget.try_reserve()
    monkeypatch.setattr(service, "_process_one", lambda *args, **kwargs: None)

    try:
        service._execute_task_impl(task["id"], "local", preserve_image_budget=preserve)

        assert image_budget.peek_budget(task["id"], draft_ids[0]) is budgets[0]
        assert budgets[0].used == 1
        if preserve:
            assert image_budget.peek_budget(task["id"], draft_ids[1]) is budgets[1]
            assert budgets[1].used == 1
        else:
            assert image_budget.peek_budget(task["id"], draft_ids[1]) is None
    finally:
        image_budget.reset_budget(task["id"], draft_ids)


@pytest.mark.parametrize("preserve", [False, True])
@pytest.mark.parametrize("preflight", [False, True])
def test_execute_entry_forwards_budget_flag(
    monkeypatch: pytest.MonkeyPatch, preserve: bool, preflight: bool
) -> None:
    service = object.__new__(ProductProcessingService)
    task = {"status": "queued", "preflight_only": preflight}
    monkeypatch.setattr(service, "_require_task", lambda *args: task)
    monkeypatch.setattr(service, "_task_remote_token", lambda *args: "test-token")
    service._task_execution_gate = nullcontext()
    calls: list[tuple] = []
    monkeypatch.setattr(
        service, "_execute_task_impl",
        lambda *args, **kwargs: calls.append(("impl", args, kwargs)) or task,
    )
    monkeypatch.setattr(
        service, "_execute_task_direct",
        lambda *args, **kwargs: calls.append(("direct", args, kwargs)) or task,
    )

    if preserve:
        service._execute_task(1, "local", preserve_image_budget=True)
    else:
        service._execute_task(1, "local")

    assert calls == [(
        "impl" if preflight else "direct",
        (1, "local") if preflight else (1, "local", "test-token"),
        {"preserve_image_budget": preserve},
    )]


@pytest.mark.parametrize("preserve", [False, True])
def test_execute_direct_forwards_budget_flag_without_external_calls(
    monkeypatch: pytest.MonkeyPatch, preserve: bool
) -> None:
    service = object.__new__(ProductProcessingService)
    task = {"settings": {}, "items": []}
    monkeypatch.setattr(service, "_require_task", lambda *args: task)
    monkeypatch.setattr(service, "_required_direct_providers", lambda *args, **kwargs: set())
    monkeypatch.setattr(service, "_settle_open_batch", lambda *args: None)
    service._task_execution_gate = nullcontext()
    monkeypatch.setattr(
        service_module, "_batch_billing_client",
        lambda: SimpleNamespace(freeze_batch_points=lambda *args: {"freeze_id": "test-only", "keys": []}),
    )
    monkeypatch.setattr(service_module, "_billing_call_with_retry", lambda func, *args: func(*args))
    monkeypatch.setattr(service_module, "_remember_batch_freeze", lambda *args, **kwargs: None)
    monkeypatch.setattr(service_module, "merge_builtin_keys", lambda *args: {})
    monkeypatch.setattr(service_module, "parse_image_plan", lambda *args: None)
    monkeypatch.setattr(service_module, "image_chain_supplied", lambda *args: False)
    monkeypatch.setattr(service_module, "local_image_chain", lambda: None)
    monkeypatch.setattr(service_module, "server_ai_context", lambda *args, **kwargs: nullcontext())
    calls: list[dict] = []
    monkeypatch.setattr(
        service, "_execute_task_impl",
        lambda *args, **kwargs: calls.append(kwargs) or task,
    )

    service._execute_task_direct(1, "local", "test-token", preserve_image_budget=preserve)

    assert calls == [{"preserve_image_budget": preserve}]


@pytest.mark.parametrize("async_mode", [False, True])
def test_resume_preserves_completed_and_pending_image_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_mode: bool
) -> None:
    from wh_local.modules.product_processing.domain import image_budget

    service = _service(tmp_path)
    task, item_a, item_b = _task_with_two_items(service)
    task_id = int(task["id"])
    service.repository.merge_task_settings(task_id, "local", async_mode=async_mode)
    service.repository.update_item_progress(
        task_id, int(item_a["item_id"]), status="completed",
        result={"optimized_title": "done"}, workspace_id="local",
    )
    service.repository.set_task_status(task_id, "running", "local")
    service.pause_task(task_id, "local")
    draft_ids = [int(item["product_draft_id"]) for item in (item_a, item_b)]
    image_budget.reset_budget(task_id, draft_ids)
    budgets = [image_budget.budget_for(task_id, draft_id) for draft_id in draft_ids]
    for budget in budgets:
        for _ in range(budget.total):
            assert budget.try_reserve()
    monkeypatch.setattr(service, "_process_one", lambda *args, **kwargs: None)
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: False)
    calls: list[bool] = []

    def execute_without_billing(
        tid: int, workspace_id: str, *, preserve_image_budget: bool
    ) -> dict[str, Any]:
        calls.append(preserve_image_budget)
        return service._execute_task_impl(
            tid, workspace_id, preserve_image_budget=preserve_image_budget
        )

    monkeypatch.setattr(service, "_execute_task", execute_without_billing)
    workers = []
    original_thread = service_module.threading.Thread

    def record_thread(*args: Any, **kwargs: Any) -> Any:
        worker = original_thread(*args, **kwargs)
        if str(kwargs.get("name", "")).startswith("pp-task-"):
            workers.append(worker)
        return worker

    monkeypatch.setattr(service_module.threading, "Thread", record_thread)
    try:
        service.resume_task(task_id, "local", remote_token="test-token")
        if async_mode:
            assert len(workers) == 1
            workers[0].join(timeout=10)
            assert not workers[0].is_alive()
        else:
            assert workers == []

        assert calls == [True]
        for draft_id, budget in zip(draft_ids, budgets):
            assert image_budget.peek_budget(task_id, draft_id) is budget
            assert budget.used == budget.total
            assert not budget.try_reserve()
        final = service.repository.get_task(task_id, "local")
        assert final["status"] == "paused"
        assert final["items"][0]["status"] == "completed"
        assert final["items"][1]["status"] in {"pending", "running"}
    finally:
        for worker in workers:
            worker.join(timeout=10)
        image_budget.reset_budget(task_id, draft_ids)


@pytest.mark.parametrize("preserve", [False, True])
def test_background_execution_preserves_flag_and_legacy_mock_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preserve: bool
) -> None:
    service = _service(tmp_path)
    task, _item_a, _item_b = _task_with_two_items(service)
    task_id = int(task["id"])
    monkeypatch.setattr(service_module, "ocr_gate_enabled", lambda: False)
    calls: list[tuple] = []
    if preserve:
        def execute(tid: int, workspace_id: str, *, preserve_image_budget: bool) -> dict:
            calls.append((tid, workspace_id, preserve_image_budget))
            return {}
    else:
        def execute(tid: int, workspace_id: str) -> dict:
            calls.append((tid, workspace_id))
            return {}
    monkeypatch.setattr(service, "_execute_task", execute)
    workers = []
    original_thread = service_module.threading.Thread

    def record_thread(*args: Any, **kwargs: Any) -> Any:
        worker = original_thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(service_module.threading, "Thread", record_thread)
    if preserve:
        launched = service._launch_background_execute(task_id, "local", preserve_image_budget=True)
    else:
        launched = service._launch_background_execute(task_id, "local")
    assert launched is True
    assert len(workers) == 1
    workers[0].join(timeout=10)
    assert not workers[0].is_alive()
    assert calls == [(task_id, "local", True) if preserve else (task_id, "local")]
