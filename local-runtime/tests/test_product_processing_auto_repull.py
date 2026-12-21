"""产品处理失败项自动补跑逻辑测试。

验证 _maybe_launch_auto_repull 的判定与状态流转：
仅对 retryable 的技术失败项自动补跑、有轮次上限、不重复触发。
"""

from __future__ import annotations

import threading
import time

import pytest

from wh_local.modules.product_processing import service as service_module


class FakeRepository:
    def __init__(self, task: dict):
        self.task = task
        self.settings_updates: list[dict] = []
        self.reset_calls: list[list[int]] = []

    def get_task(self, task_id: int, workspace_id: str) -> dict:
        return self.task

    def merge_task_settings(self, task_id: int, workspace_id: str, **updates: object) -> dict:
        self.settings_updates.append(updates)
        self.task.setdefault("settings", {}).update(updates)
        return self.task

    def reset_failed_items(self, task_id: int, workspace_id: str, *, draft_ids: list[int] | None = None) -> bool:
        self.reset_calls.append(draft_ids or [])
        for item in self.task["items"]:
            if item["status"] in {"failed", "attention_required"}:
                if draft_ids is None or item.get("product_draft_id") in draft_ids:
                    item["status"] = "pending"
        return True


def _make_service(repository: FakeRepository) -> service_module.ProductProcessingService:
    service = object.__new__(service_module.ProductProcessingService)
    service.repository = repository
    service._task_worker_lock = threading.Lock()
    service._task_workers = {}
    service._task_remote_tokens = {}
    service._submission_lock = threading.RLock()
    service._task_execution_gate = threading.BoundedSemaphore(1)
    return service


def _task_with_failures() -> dict:
    return {
        "id": 1,
        "status": "partial_failure",
        "settings": {},
        "items": [
            {"id": 11, "item_id": 11, "product_draft_id": 100, "status": "failed",
             "result": {"retryable": True, "failure_class": "technical_retryable"}},
            {"id": 12, "item_id": 12, "product_draft_id": 101, "status": "failed",
             "result": {"retryable": False, "failure_class": "configuration_blocked"}},
            {"id": 13, "item_id": 13, "product_draft_id": 102, "status": "completed", "result": {}},
        ],
    }


def _retryable_failures() -> list[dict]:
    return [{
        "id": 11, "item_id": 11, "product_draft_id": 100, "status": "failed",
        "result": {"retryable": True, "failure_class": "technical_retryable"},
    }]


def test_auto_repull_only_targets_retryable_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = FakeRepository(_task_with_failures())
    service = _make_service(repository)
    launched: list[tuple[int, list[int]]] = []
    monkeypatch.setattr(
        service,
        "_launch_auto_repull",
        lambda task_id, workspace_id, draft_ids, **kwargs: launched.append((task_id, draft_ids)),
    )

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == [(1, [100])]  # 仅技术可重试的草稿 100，配置阻断的 101 不自动补跑
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "running"
    assert state["total"] == 1
    assert state["round"] == 1


@pytest.mark.parametrize("completed", [[], ["headline_hero"]])
def test_studio_single_attempt_never_restarts_with_whole_product(monkeypatch, completed):
    task = _task_with_failures()
    task["settings"] = {"marketing_images": True}
    item = task["items"][0]
    item["result"]["media_integrity"] = {"marketing": {
        "single_attempt_templates": ["headline_hero"],
        "completed": completed,
    }}
    # 不依赖会被截短的诊断日志，持久结果必须阻止整商品重跑。
    item["result"]["ai_notes"] = []
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args, **kwargs: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", [item])

    assert launched == []
    assert repository.reset_calls == []


def test_auto_repull_skipped_without_retryable_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = FakeRepository(_task_with_failures())
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", [])

    assert launched == []
    assert repository.settings_updates == []


def test_auto_repull_marks_repull_round_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task_with_failures()
    task["settings"] = {"_auto_repull": {"status": "running", "round": 1, "total": 1}}
    # 补跑后：草稿 100 已成功，101 仍是配置阻断
    task["items"][0]["status"] = "completed"
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []  # 补跑轮结束不再触发下一轮
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "completed"
    assert "自动补跑完成" in state["message"]
    assert "全部成功" not in state["message"]
    assert "人工处理" in state["message"]


def test_auto_repull_all_succeeded_still_marks_round_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补跑轮全部成功（failures 为空）也必须写 completed 终态。

    回归：修复前 `if not failures: return` 会让补跑轮结束时即使全部成功也
    提前返回，_auto_repull 永远停在 running，前端一直显示「正在重试波动链接」。
    """
    task = _task_with_failures()
    task["settings"] = {"_auto_repull": {"status": "running", "round": 1, "total": 1}}
    # 补跑后全部成功：没有任何 failed / attention_required 剩余
    for item in task["items"]:
        if item["status"] in {"failed", "attention_required"}:
            item["status"] = "completed"
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", [])

    assert launched == []
    assert repository.settings_updates, "补跑轮结束时必须写入终态"
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "completed"
    assert "全部成功" in state["message"]


def test_auto_repull_respects_max_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WH_PP_AUTO_REPULL_ROUNDS", "1")
    task = _task_with_failures()
    task["settings"] = {"_auto_repull": {"status": "completed", "round": 1, "total": 1}}
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []
    assert repository.settings_updates == []


def test_auto_repull_disabled_when_rounds_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WH_PP_AUTO_REPULL_ROUNDS", "0")
    repository = FakeRepository(_task_with_failures())
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []
    assert repository.settings_updates == []


def test_auto_repull_disabled_by_task_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """任务提交时选择「不自动修复失败项」（auto_repull=false）则跳过自动补跑。"""
    task = _task_with_failures()
    task["settings"] = {"auto_repull": False}
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []
    assert repository.settings_updates == []


def test_auto_repull_skipped_for_billed_task_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task_with_failures()
    task["settings"] = {"_billing": {"account_id": "acct-1"}}
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []
    assert repository.settings_updates == []


def test_auto_repull_launches_for_billed_task_with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """计费任务仍有远程 token 时必须自动补跑，并把 token 传给补跑线程。

    回归：任务收尾的计费清理会把 token 从内存移除，启动判定必须在清理前
    捕获 token（修复前这里会误判为无 token 而跳过，导致用户仍需手动重试）。
    """
    task = _task_with_failures()
    task["settings"] = {"_billing": {"account_id": "acct-1"}, "_retry_mode": "paid"}
    repository = FakeRepository(task)
    service = _make_service(repository)
    service._task_remote_tokens = {1: "tok-1"}
    launched: list[tuple[int, list[int], str]] = []
    monkeypatch.setattr(
        service,
        "_launch_auto_repull",
        lambda task_id, workspace_id, draft_ids, remote_token="": launched.append(
            (task_id, draft_ids, remote_token)
        ),
    )

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == [(1, [100], "tok-1")]
    assert task["settings"]["_retry_mode"] == "paid"
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "running"


def test_auto_repull_default_caps_each_link_at_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认上限 1 轮：失败链接最多自动重试一次，重试后仍失败不再进入下一轮（不无限循环）。"""
    monkeypatch.delenv("WH_PP_AUTO_REPULL_ROUNDS", raising=False)
    task = _task_with_failures()
    # 已处于自动补跑第 1 轮（running），补跑后草稿 100 仍失败
    task["settings"] = {"_auto_repull": {"status": "running", "round": 1, "total": 1}}
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args: launched.append(args))

    service._maybe_launch_auto_repull(1, "local", _retryable_failures())

    assert launched == []  # 已达默认上限 1 轮，不再发起下一轮
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "completed"
    assert "自动重试 1 轮" in state["message"]


def test_auto_repull_default_launches_single_round_then_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次收尾触发恰好 1 轮自动重试；该轮结束仍失败即达到上限并停止。"""
    monkeypatch.delenv("WH_PP_AUTO_REPULL_ROUNDS", raising=False)
    repository = FakeRepository(_task_with_failures())
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *args, **kwargs: launched.append(args))

    # 第一次：任务收尾 → 发起第 1 轮
    service._maybe_launch_auto_repull(1, "local", _retryable_failures())
    assert len(launched) == 1
    assert repository.settings_updates[-1]["_auto_repull"]["round"] == 1

    # 第 1 轮结束仍失败 → 达到上限，不再发起下一轮
    service._maybe_launch_auto_repull(1, "local", _retryable_failures())
    assert len(launched) == 1
    assert repository.settings_updates[-1]["_auto_repull"]["status"] == "completed"


def test_auto_repull_waits_for_original_worker_to_leave(monkeypatch: pytest.MonkeyPatch) -> None:
    """补跑线程必须等待原执行线程注销后再重置并执行。

    回归：任务收尾（计费结算等）可能超过 1 秒，若补跑线程 1 秒后误判原线程
    仍存活而直接放弃，_auto_repull 会永远停在 running。
    """
    task = _task_with_failures()
    task["settings"] = {"_billing": {"account_id": "acct-1"}}
    repository = FakeRepository(task)
    service = _make_service(repository)
    service._task_remote_tokens = {1: "tok-1"}

    # 模拟原执行线程：仍占着 worker 注册表（任务收尾中）
    original_gate = threading.Event()

    def _holder() -> None:
        original_gate.wait(timeout=10)

    holder = threading.Thread(target=_holder, daemon=True)
    with service._task_worker_lock:
        service._task_workers[("local", 1)] = holder  # key = (workspace_id, task_id)
    holder.start()

    executed: list[tuple[int, bool, str]] = []
    monkeypatch.setattr(
        service,
        "_execute_task",
        lambda tid, ws, *, preserve_image_budget=False: executed.append(
            (int(tid), preserve_image_budget, task["settings"]["_retry_mode"])
        ) or {},
    )

    service._launch_auto_repull(1, "local", [100], remote_token="tok-1")

    # 补跑线程进入等待，尚未重置/执行
    time.sleep(1.5)
    assert executed == []
    assert repository.reset_calls == []

    # 释放原执行线程，补跑线程应继续：重置失败项并重新执行
    original_gate.set()
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and not executed:
        time.sleep(0.1)
    assert executed == [(1, True, "free")]
    assert repository.reset_calls == [[100]]


def test_auto_repull_freeze_failure_leaves_task_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task_with_failures()
    task["status"] = "queued"
    repository = FakeRepository(task)
    service = _make_service(repository)
    failed = threading.Event()

    def fail_task(task_id, reason, workspace_id):
        assert (task_id, workspace_id) == (1, "local")
        task["status"] = "partial_failure"
        task["items"][0]["status"] = "failed"

    def freeze_failed(*args, **kwargs):
        raise RuntimeError("freeze unavailable")

    merge_settings = repository.merge_task_settings

    def track_settings(*args, **kwargs):
        result = merge_settings(*args, **kwargs)
        if kwargs.get("_auto_repull", {}).get("status") == "failed":
            failed.set()
        return result

    monkeypatch.setattr(repository, "fail_task_execution", fail_task, raising=False)
    monkeypatch.setattr(repository, "merge_task_settings", track_settings)
    monkeypatch.setattr(service, "_cleanup_terminal_billing_state", lambda *_: None)
    monkeypatch.setattr(service, "_execute_task", freeze_failed)
    service._launch_auto_repull(1, "local", [100], remote_token="tok-1")

    assert failed.wait(timeout=5)
    assert task["status"] == "partial_failure"
    assert task["items"][0]["status"] == "failed"
    assert task["items"][2]["status"] == "completed"


@pytest.mark.parametrize("retryable", [False, None])
def test_first_round_filters_non_retryable_failures(
    monkeypatch: pytest.MonkeyPatch, retryable: bool | None
) -> None:
    task = _task_with_failures()
    task["items"][0]["result"]["retryable"] = retryable
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *a, **kw: launched.append(a))

    service._maybe_launch_auto_repull(1, "local", task["items"])

    assert launched == []
    assert repository.settings_updates == []


@pytest.mark.parametrize("round_no", [0, 1])
@pytest.mark.parametrize("completed,carousel", [(["hero"], []), ([], ["existing.jpg"]), ([], [])])
def test_marketing_partial_keeps_existing_images_but_allows_empty_retry(
    monkeypatch: pytest.MonkeyPatch, round_no: int, completed: list, carousel: list
) -> None:
    monkeypatch.setenv("WH_PP_AUTO_REPULL_ROUNDS", "3")
    task = _task_with_failures()
    task["settings"] = {"marketing_images": True}
    if round_no:
        task["settings"]["_auto_repull"] = {"status": "running", "round": round_no, "total": 1}
    item = task["items"][0]
    item["status"] = "attention_required"
    item["result"].update({
        "partial_result": True,
        "media_integrity": {"marketing": {"completed": completed}},
        "carousel_image_paths": carousel,
    })
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *a, **kw: launched.append(a))

    service._maybe_launch_auto_repull(1, "local", [item])

    if completed or carousel:
        assert launched == []
        assert item["result"]["carousel_image_paths"] == carousel
        assert item["result"]["media_integrity"]["marketing"]["completed"] == completed
        if round_no:
            state = repository.settings_updates[-1]["_auto_repull"]
            assert state["status"] == "completed"
            assert "人工处理" in state["message"]
            assert "全部成功" not in state["message"]
    else:
        assert len(launched) == 1
        assert launched[0][2] == [100]


@pytest.mark.parametrize("round_no", [0, 1])
def test_non_marketing_partial_retains_retry_behavior(
    monkeypatch: pytest.MonkeyPatch, round_no: int
) -> None:
    monkeypatch.setenv("WH_PP_AUTO_REPULL_ROUNDS", "3")
    task = _task_with_failures()
    if round_no:
        task["settings"]["_auto_repull"] = {"status": "running", "round": round_no, "total": 1}
    item = task["items"][0]
    item["result"].update({"partial_result": True, "carousel_image_paths": ["existing.jpg"]})
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *a, **kw: launched.append(a))

    service._maybe_launch_auto_repull(1, "local", [item])

    assert len(launched) == 1
    assert launched[0][2] == [100]


def test_later_round_non_retryable_failure_finishes_for_manual_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WH_PP_AUTO_REPULL_ROUNDS", "3")
    task = _task_with_failures()
    task["items"][0]["result"]["retryable"] = False
    task["settings"]["_auto_repull"] = {"status": "running", "round": 1, "total": 1}
    repository = FakeRepository(task)
    service = _make_service(repository)
    launched: list = []
    monkeypatch.setattr(service, "_launch_auto_repull", lambda *a, **kw: launched.append(a))

    service._maybe_launch_auto_repull(1, "local", task["items"])

    assert launched == []
    state = repository.settings_updates[-1]["_auto_repull"]
    assert state["status"] == "completed"
    assert "人工处理" in state["message"]
    assert "全部成功" not in state["message"]
