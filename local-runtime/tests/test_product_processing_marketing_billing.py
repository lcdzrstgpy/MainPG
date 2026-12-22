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
        {"link_idx": 1, "subitems": [{"feature": MARKETING_BILLING_FEATURE, "status": "success"}]},
        {"link_idx": 2, "subitems": [{"feature": MARKETING_BILLING_FEATURE, "status": "no_return"}]},
    ]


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
