from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from wh_local.data_collection.plugin_queue import (
    TEMU_CAPTURE_ALL,
    DataCollectionPluginQueue,
)
from wh_local.modules.order_profit.repository import OrderProfitRepository
from wh_local.modules.order_profit.service import OrderProfitService


def _ingest_order(service: OrderProfitService) -> None:
    items = [
        {
            "parent_order_sn": "PO-COST",
            "sub_order_sn": "SUB-1",
            "sku_id": "SKU-1",
            "quantity": 1,
            "gmv": 100,
            "gmv_cny": 100,
            "gmv_currency": "CNY",
            "shop_name": "北美一号",
        },
        {
            "parent_order_sn": "PO-COST",
            "sub_order_sn": "SUB-2",
            "sku_id": "SKU-2",
            "quantity": 2,
            "gmv": 200,
            "gmv_cny": 200,
            "gmv_currency": "CNY",
            "shop_name": "北美一号",
        },
    ]
    service._ingest(
        "default",
        SimpleNamespace(command_id=1),
        {
            "ok": True,
            "capture_mode": "order_list",
            "items": items,
            "capturedAt": "2026-10-27T00:00:00Z",
        },
    )


def test_update_order_cost_distributes_by_quantity(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    service = OrderProfitService(repository)
    _ingest_order(service)

    result = service.update_order_cost("default", "PO-COST", purchase_cost_cny=90)
    assert result["updated"] == 2

    rows = {row["sku_id"]: row for row in repository.list_items_by_parent("default", "PO-COST")}
    # 按件数 1:2 分摊 90 元
    assert rows["SKU-1"]["manual_cost_cny"] == pytest.approx(30)
    assert rows["SKU-2"]["manual_cost_cny"] == pytest.approx(60)
    assert rows["SKU-1"]["purchase_cost_cny"] == pytest.approx(30)
    assert rows["SKU-1"]["cost_source"] == "manual"
    # 利润按新成本重算：100 - 佣金5 - 成本30
    assert rows["SKU-1"]["profit_estimate_cny"] == pytest.approx(65)


def test_update_order_cost_can_be_cleared(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    service = OrderProfitService(repository)
    _ingest_order(service)
    service.update_order_cost("default", "PO-COST", purchase_cost_cny=90)

    service.update_order_cost("default", "PO-COST", purchase_cost_cny=None)
    rows = repository.list_items_by_parent("default", "PO-COST")
    assert all(row["manual_cost_cny"] is None for row in rows)
    assert all(row["purchase_cost_cny"] is None for row in rows)


def test_update_order_cost_rejects_negative(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    service = OrderProfitService(repository)
    _ingest_order(service)
    with pytest.raises(ValueError):
        service.update_order_cost("default", "PO-COST", purchase_cost_cny=-1)


def test_sku_cost_preview_is_shop_scoped_and_rejects_invalid_values(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    service = OrderProfitService(repository)
    _ingest_order(service)
    service.save_sku_costs("default", [{"sku_id": "SKU-1", "unit_cost_cny": 5, "shop_name": "北美一号"}])

    preview = service.preview_sku_costs(
        "default",
        [
            {"sku_id": "SKU-1", "unit_cost_cny": 7, "row": 2},
            {"sku_id": "SKU-2", "unit_cost_cny": "NaN", "row": 3},
            {"sku_id": "UNKNOWN", "unit_cost_cny": 1, "row": 4},
        ],
    )
    assert preview["preview"] is True
    assert preview["items"] == [{
        "sku_id": "SKU-1",
        "unit_cost_cny": 7.0,
        "previous_cost_cny": 5.0,
        "shop_name": "北美一号",
    }]
    assert len(preview["issues"]) == 2
    assert repository.sku_manual_cost("default", "北美一号", "SKU-1") == 5


def test_sku_cost_import_requires_shop_when_same_sku_is_ambiguous(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    service = OrderProfitService(repository)
    _ingest_order(service)
    second_shop = {
        "parent_order_sn": "PO-OTHER",
        "sub_order_sn": "SUB-OTHER",
        "sku_id": "SKU-1",
        "quantity": 1,
        "gmv": 50,
        "gmv_cny": 50,
        "gmv_currency": "CNY",
        "shop_name": "欧洲一号",
    }
    service._ingest("default", SimpleNamespace(command_id=2), {
        "ok": True, "capture_mode": "order_list", "items": [second_shop],
        "capturedAt": "2026-10-27T00:00:00Z",
    })

    preview = service.preview_sku_costs(
        "default", [{"sku_id": "SKU-1", "unit_cost_cny": 5, "row": 2}], shop="all"
    )
    assert preview["items"] == []
    assert "选择具体店铺" in preview["issues"][0]["reason"]


def test_settlements_by_order_batches_large_requests_and_keeps_shop_rows(tmp_path: Path) -> None:
    repository = OrderProfitRepository(tmp_path / "op.sqlite3")
    repository.upsert_settlements("default", [{"parent_order_sn": "PO-SAME", "settlement_amount": 10}], shop_name="北美一号")
    repository.upsert_settlements("default", [{"parent_order_sn": "PO-SAME", "settlement_amount": 20}], shop_name="欧洲一号")

    wanted = [("北美一号", f"PO-{index}") for index in range(450)]
    wanted.extend([("北美一号", "PO-SAME"), ("欧洲一号", "PO-SAME")])
    rows = repository.settlements_by_order("default", wanted)
    assert len(rows) == 2
    assert rows[("北美一号", "PO-SAME")]["settlement_amount"] == 10
    assert rows[("欧洲一号", "PO-SAME")]["settlement_amount"] == 20


def test_progress_accumulates_steps(tmp_path: Path) -> None:
    queue = DataCollectionPluginQueue(tmp_path / "queue.sqlite3")
    session = queue.create_session(
        actor_id="local-demo-admin",
        workspace_id="default",
        capabilities={TEMU_CAPTURE_ALL: True},
    )
    service = OrderProfitService(
        OrderProfitRepository(tmp_path / "op.sqlite3"), plugin_queue=queue
    )
    command = queue.queue_command(
        actor_id="local-demo-admin",
        workspace_id="default",
        session_id=session["session_id"],
        command_type=TEMU_CAPTURE_ALL,
        payload={},
        idempotency_key="progress-1",
    )

    service.report_progress(
        "default",
        command.command_id,
        {"key": "store", "state": "running", "label": "店铺首页", "step": 1, "step_total": 3},
    )
    service.report_progress(
        "default",
        command.command_id,
        {
            "key": "store",
            "state": "ok",
            "label": "店铺首页",
            "detail": "待发货 12 · 在售 111",
            "step": 1,
            "step_total": 3,
            "percent": 33,
        },
    )
    service.report_progress(
        "default",
        command.command_id,
        {"key": "traffic", "state": "running", "label": "商品流量", "step": 2, "step_total": 3, "percent": 33},
    )

    status = service.capture_status("default", command.command_id)
    steps = status["progress"]["steps"]
    assert [step["key"] for step in steps] == ["store", "traffic"]
    assert steps[0]["state"] == "ok"
    assert steps[0]["detail"] == "待发货 12 · 在售 111"
    assert steps[1]["state"] == "running"
