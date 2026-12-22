"""精选处理一口价计费口径：一个商品一轮 = 40 积分（marketing_images 专属计费项）。

服务端 billing_pricing_items 把 marketing_images 定价项设为 40 后生效（待服务端确认）；
这里锁定客户端契约：冻结 scope 只报专属项、结算只报专属子项、预估固定 40/商品。
"""

from __future__ import annotations

from wh_local.modules.product_processing.api.router import _billing_points_per_item
from wh_local.modules.product_processing.batch_billing import (
    MARKETING_BILLING_FEATURE,
    MARKETING_LINK_POINTS,
    billing_freeze_scope,
    derive_item_results,
)


def _marketing_settings() -> dict:
    return {
        "marketing_images": True,
        "marketing_mode": "single",
        "processing_scope": ["title", "details", "product_dimensions", "marketing_images"],
    }


def _processing_settings() -> dict:
    return {
        "title_optimize": True,
        "description": True,
        "size": True,
        "grid_image": True,
        "detail_image": False,
        "processing_scope": ["title", "details", "product_dimensions", "four_grid"],
    }


def test_marketing_freeze_scope_is_single_priced_item() -> None:
    assert billing_freeze_scope(_marketing_settings()) == [MARKETING_BILLING_FEATURE]


def test_processing_freeze_scope_keeps_raw_processing_scope() -> None:
    assert billing_freeze_scope(_processing_settings()) == [
        "title",
        "details",
        "product_dimensions",
        "four_grid",
    ]


def test_marketing_settle_reports_single_priced_item() -> None:
    items = derive_item_results(
        [{"status": "completed"}, {"status": "failed"}],
        _marketing_settings(),
    )
    assert items == [
        {
            "link_idx": 1,
            "subitems": [{"feature": MARKETING_BILLING_FEATURE, "status": "success"}],
            "refund_percent": 0,
        },
        {
            "link_idx": 2,
            "subitems": [{"feature": MARKETING_BILLING_FEATURE, "status": "no_return"}],
            "refund_percent": 100,
        },
    ]


def _marketing_item(status: str, requested: list[str], completed: list[str]) -> dict:
    return {
        "status": status,
        "result": {
            "media_integrity": {
                "marketing": {"requested": list(requested), "completed": list(completed)},
            },
        },
    }


def test_marketing_refund_is_25_percent_per_failed_layout_regardless_of_selected() -> None:
    cases = [
        # (requested, completed, expected_refund_percent)
        (["a", "b", "c", "d"], ["a", "b", "c", "d"], 0),
        (["a", "b", "c", "d"], ["a", "b", "c"], 25),
        (["a", "b", "c", "d"], ["a", "b"], 50),
        (["a", "b", "c", "d"], ["a"], 75),
        (["a", "b", "c", "d"], [], 100),
        # 只选两个：失败 1 个仍 25%，两个都失败才 50%（不看用户选了几个）
        (["a", "b"], ["b"], 25),
        (["a", "b"], [], 50),
        (["a"], [], 25),
    ]
    for requested, completed, expected in cases:
        items = derive_item_results(
            [_marketing_item("completed", requested, completed)],
            _marketing_settings(),
        )
        assert items[0]["refund_percent"] == expected, (requested, completed)
        sub_status = "success" if expected == 0 else ("no_return" if expected == 100 else "intercept")
        assert items[0]["subitems"] == [{"feature": MARKETING_BILLING_FEATURE, "status": sub_status}]


def test_marketing_skipped_layout_counts_as_failed_and_ignores_auto_detail() -> None:
    # 3/4 版式成功但材质版式被跳过（completed 状态）：仍按 1 个失败版式退 25%。
    item = _marketing_item("completed", ["a", "b", "c", "material_macro"], ["a", "b", "c"])
    items = derive_item_results([item], _marketing_settings())
    assert items[0]["refund_percent"] == 25
    # 4 个版式全过、只有自动详情/人物图失败（attention_required）：只看版式，不退款。
    item = _marketing_item("attention_required", ["a", "b", "c", "d"], ["a", "b", "c", "d"])
    items = derive_item_results([item], _marketing_settings())
    assert items[0]["refund_percent"] == 0


def test_marketing_cancelled_and_paid_retry_semantics() -> None:
    cancelled = derive_item_results([{"status": "running"}], _marketing_settings(), cancelled=True)
    assert cancelled[0]["subitems"] == [
        {"feature": MARKETING_BILLING_FEATURE, "status": "intercept"}
    ]

    retried = derive_item_results(
        [{"status": "failed", "billing_retried": True}],
        _marketing_settings(),
        paid_retry=True,
    )
    assert retried[0]["paid_retry"] is True
    assert retried[0]["subitems"] == [
        {"feature": MARKETING_BILLING_FEATURE, "status": "success", "retried": True}
    ]


def test_processing_settle_keeps_subitem_breakdown() -> None:
    items = derive_item_results([{"status": "completed"}], _processing_settings())
    assert [sub["feature"] for sub in items[0]["subitems"]] == [
        "title",
        "description",
        "product_dimensions",
        "four_grid",
    ]


def test_marketing_estimate_is_flat_40_per_product() -> None:
    payload = {"processing_scope": ["title", "details", "product_dimensions", "marketing_images"]}
    assert _billing_points_per_item(payload, {}) == float(MARKETING_LINK_POINTS)
    assert MARKETING_LINK_POINTS == 40
    assert _billing_points_per_item(
        {"processing_scope": ["title", "details"], "marketing_images": True}, {},
    ) == float(MARKETING_LINK_POINTS)


def test_normalize_settings_syncs_marketing_scope_and_flag() -> None:
    from wh_local.modules.product_processing.service import ProductProcessingService

    by_flag = ProductProcessingService._normalize_settings(
        {"marketing_images": True, "processing_scope": ["title", "details"]}
    )
    assert by_flag["marketing_images"] is True
    assert "marketing_images" in by_flag["processing_scope"]

    by_scope = ProductProcessingService._normalize_settings(
        {"processing_scope": ["title", "marketing_images"], "marketing_mode": "single"}
    )
    assert by_scope["marketing_images"] is True
    assert "marketing_images" in by_scope["processing_scope"]

    legacy = ProductProcessingService._normalize_settings(
        {
            "title_optimize": False, "description": False, "size": False,
            "grid_image": False, "detail_image": False, "image_rewrite": False,
            "marketing_images": True,
        }
    )
    assert legacy["processing_scope"] == ["marketing_images"]
    assert legacy["marketing_images"] is True

    plain = ProductProcessingService._normalize_settings(
        {"processing_scope": ["title"], "marketing_mode": "set"}
    )
    assert plain["marketing_images"] is False
    assert plain["marketing_mode"] == "single"
