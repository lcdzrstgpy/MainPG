from wh_local.data_collection.contracts import SourceVariantRecord
from wh_local.data_collection.routes import (
    _plugin_physical_evidence,
    _plugin_product_to_draft,
    _plugin_variant_records,
)


def test_plugin_variant_records_keep_distinct_attribute_combinations_with_reused_sku_id() -> None:
    records = _plugin_variant_records(
        {
            "product_id": "temu-1",
            "platform": "temu",
            "currency": "USD",
            "variant_combinations": [
                {"source_sku_id": "color-gray", "attributes": {"颜色": "灰色", "尺码": "单人"}, "price": "$10.49"},
                {"source_sku_id": "color-gray", "attributes": {"颜色": "灰色", "尺码": "双人"}, "price": "$10.49"},
                {"source_sku_id": "color-white", "attributes": {"颜色": "米白", "尺码": "单人"}, "price": "$10.49"},
                {"source_sku_id": "color-white", "attributes": {"颜色": "米白", "尺码": "双人"}, "price": "$10.49"},
            ],
        }
    )

    assert len(records) == 4
    assert {tuple(record["attributes"].values()) for record in records} == {
        ("灰色", "单人"), ("灰色", "双人"), ("米白", "单人"), ("米白", "双人")
    }


def test_plugin_variant_records_preserve_foreign_source_price_without_calling_it_cny() -> None:
    [record] = _plugin_variant_records(
        {
            "product_id": "temu-2",
            "platform": "temu",
            "currency": "USD",
            "variant_combinations": [
                {"attributes": {"颜色": "深蓝"}, "price": "$17.44", "currency": "USD"}
            ],
        }
    )

    assert record["source_price"] == 17.44
    assert record["source_currency"] == "USD"
    assert record["price_cny"] is None
    assert SourceVariantRecord(**record).source_currency == "USD"


def test_plugin_variant_records_use_the_product_main_image_when_a_text_only_sku_has_no_image() -> None:
    [record] = _plugin_variant_records(
        {
            "product_id": "temu-size-only",
            "platform": "temu",
            "variant_combinations": [
                {"attributes": {"尺码": "双人沙发 90*160cm"}, "price": "$10.34"}
            ],
        },
        fallback_image_url="https://img.kwcdn.com/product/fancy/sofa-main.jpg",
    )

    assert record["image_url"] == "https://img.kwcdn.com/product/fancy/sofa-main.jpg"


def test_plugin_selected_sku_weight_beats_generic_page_weight() -> None:
    weight_text, _package = _plugin_physical_evidence(
        {
            "weight_text": "重量 50g",
            "employee_action_weight_kg": 0.32,
        }
    )

    assert weight_text == "重量 0.32kg"


def test_plugin_draft_preserves_visible_parameter_table_for_processing() -> None:
    draft = _plugin_product_to_draft(
        {
            "platform": "1688",
            "product_id": "offer-1",
            "product_link": "https://detail.1688.com/offer/1.html",
            "title": "Pumpkin decoration",
            "source_attributes": {"商品重量": "275g", "产品尺寸": "12*8*10cm"},
            "source_attribute_table": [{"key": "商品重量", "value": "275g"}],
        }
    )

    assert draft["source_attributes"]["商品重量"] == "275g"
    assert draft["weight_text"] == "重量 275g"


def test_plugin_selected_canonical_variant_weight_beats_other_variants() -> None:
    weight_text, _package = _plugin_physical_evidence(
        {
            "source_variant_records": [
                {"selected": False, "weight_text": "重量 800g"},
                {"selected": True, "weight_text": "重量 300g"},
            ]
        }
    )

    assert weight_text == "重量 300g"


def test_plugin_draft_upgrades_cdn_thumbnail_urls_to_original_images() -> None:
    """Temu 采集链接的 imageMogr2 thumbnail/50x9999 实测只返回 50px 缩略图，
    入库前必须提升为原图；否则草稿池/预检里采集下来的 SKU 图全是糊图，
    而原图本身是清晰的。"""
    thumb_sku = (
        "https://img.kwcdn.com/product/fancy/a772fc5a-5305.jpg"
        "?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E"
    )
    original_sku = "https://img.kwcdn.com/product/fancy/a772fc5a-5305.jpg"
    thumb_main = (
        "https://img.kwcdn.com/product/fancy/main.jpg"
        "?imageMogr2/format/avif/quality/50/thumbnail/150x9999%3E"
    )
    original_main = "https://img.kwcdn.com/product/fancy/main.jpg"

    draft = _plugin_product_to_draft(
        {
            "platform": "temu",
            "product_id": "temu-thumb",
            "product_link": "https://www.temu.com/x.html",
            "title": "Cat scratching post",
            "currency": "USD",
            "image_url": thumb_main,
            "image_urls": [thumb_main],
            "variant_combinations": [
                {"source_sku_id": "color-gray", "attributes": {"颜色": "灰色"}, "image_url": thumb_sku},
            ],
        }
    )

    assert draft["image_url"] == original_main
    assert draft["source_image_urls"] == [original_main]
    assert draft["source_variant_records"][0]["image_url"] == original_sku
    # 原始插件回传字段（raw_payload 里的 image_urls/variant_groups 等）也一并
    # 归一化，避免前端其它路径再次渲染到缩略图。
    assert draft["image_urls"] == [original_main]


def test_plugin_draft_ignores_placeholder_main_image_and_icon_sku_images() -> None:
    """Temu 页面混入的懒加载占位图（32x32 的 -2-gg_dtc.png）和物流角标（.slim.png）
    不能被当成主图/SKU 图：主图取过滤后的图库首图，SKU 图标回退主图。"""
    placeholder = (
        "https://img.alicdn.com/imgextra/i4/6000000006580/"
        "O1CN01of7fMiet7EH041ku_!!6000000006580-2-gg_dtc.png"
    )
    icon = "https://aimg.kwcdn.com/upload_aimg/temu/983039cc.png.slim.png"
    main = "https://img.kwcdn.com/local-goods-image/be3036d9/main.jpeg"

    draft = _plugin_product_to_draft(
        {
            "platform": "temu",
            "product_id": "temu-placeholder",
            "product_link": "https://www.temu.com/z.html",
            "title": "Raised cat bowl",
            "image_url": placeholder,
            "image_urls": [main, placeholder, icon],
            "variant_combinations": [
                {"source_sku_id": "s1", "attributes": {"颜色": "白"}, "image_url": icon},
            ],
        }
    )

    assert draft["image_url"] == main
    assert draft["source_image_urls"] == [main]
    assert draft["image_urls"] == [main]
    assert draft["source_variant_records"][0]["image_url"] == main


def test_plugin_draft_keeps_signed_image_urls_untouched() -> None:
    signed = "https://img.kwcdn.com/product/a.jpg?x-oss-process=image/resize&Expires=1&Signature=ab"

    draft = _plugin_product_to_draft(
        {
            "platform": "temu",
            "product_id": "temu-signed",
            "product_link": "https://www.temu.com/y.html",
            "title": "Signed image",
            "image_url": signed,
            "image_urls": [signed],
            "variant_combinations": [
                {"source_sku_id": "s1", "attributes": {"颜色": "白"}, "image_url": signed},
            ],
        }
    )

    assert draft["image_url"] == signed
    assert draft["source_variant_records"][0]["image_url"] == signed
