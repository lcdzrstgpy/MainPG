"""变种规格轴拆分：颜色里混入的尺码要拆成独立的 Size 轴。

1688 供货商常把尺码写进颜色选项（"蓝色 S" / "蓝色M码"），不拆的话草稿池显示成
一个属性、导出也只有一个 Color 列，店小秘导入后无法按尺码区分。
"""

from __future__ import annotations

from copy import deepcopy

import pytest

from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.repository import ProductProcessingRepository
from wh_local.modules.product_processing.service import ProductProcessingValidationError
from wh_local.modules.product_processing.domain.variant_axes import (
    normalize_variant_attributes,
    split_color_size,
)
from wh_local.modules.product_processing.domain.workbooks import (
    clean_variant_attributes,
    variant_grid_gaps,
)
from wh_local.modules.product_processing.service import ProductProcessingService


def test_split_color_size_handles_common_forms() -> None:
    assert split_color_size("蓝色 S") == ("蓝色", "S")
    assert split_color_size("蓝色S") == ("蓝色", "S")
    assert split_color_size("蓝色-S") == ("蓝色", "S")
    assert split_color_size("蓝色M码") == ("蓝色", "M")
    assert split_color_size("红色 2XL") == ("红色", "2XL")
    assert split_color_size("绿色-90cm") == ("绿色", "90CM")
    assert split_color_size("蓝色 均码") == ("蓝色", "均码")


def test_split_color_size_rejects_plain_values() -> None:
    # 尾部不是尺码，或英文单词被误切成 "Flora"+"L"
    assert split_color_size("蓝色") is None
    assert split_color_size("Floral") is None
    assert split_color_size("圣诞小熊马甲") is None
    assert split_color_size("") is None


def test_normalize_variant_attributes_splits_color_only_once() -> None:
    merged = normalize_variant_attributes({"颜色": "蓝色 S"})
    assert merged == {"颜色": "蓝色", "尺码": "S"}

    # 已经有尺码轴：不再拆，避免出现两个尺码
    existing = normalize_variant_attributes({"颜色": "蓝色 S", "尺码": "M"})
    assert existing == {"颜色": "蓝色 S", "尺码": "M"}

    # 非颜色轴不动
    assert normalize_variant_attributes({"款式": "蓝色 S"}) == {"款式": "蓝色 S"}


def test_export_cleaning_splits_color_and_size_axes() -> None:
    cleaned = clean_variant_attributes({"颜色": "蓝色 M", "材质": "棉"})
    assert cleaned == [("Color", "蓝色"), ("Size", "M"), ("Material", "棉")]


def test_sku_changes_accept_legacy_and_split_labels() -> None:
    raw = {
        "source_variant_records": [
            {"sku_id": "1", "attributes": {"颜色": "蓝色 S"}},
            {"sku_id": "2", "attributes": {"颜色": "蓝色 M"}},
        ]
    }
    # 旧删除记录用的是拆分前的 key（"蓝色 S"），仍要能命中
    ProductProcessingService._apply_sku_changes(raw, {}, ["蓝色 S"])
    kept = raw["source_variant_records"]
    assert [record["sku_id"] for record in kept] == ["2"]
    assert kept[0]["attributes"] == {"颜色": "蓝色", "尺码": "M"}


def test_sku_changes_apply_edit_with_split_label() -> None:
    raw = {"source_variant_records": [{"sku_id": "1", "attributes": {"颜色": "蓝色 L"}}]}
    ProductProcessingService._apply_sku_changes(raw, {"蓝色/L": "Lake Blue / L"}, [])
    record = raw["source_variant_records"][0]
    assert record["display_name"] == "Lake Blue / L"
    assert record["attributes"] == {"颜色": "蓝色", "尺码": "L"}
    ProductProcessingService._apply_sku_changes(raw, {"1": "Navy / L"}, [])
    assert raw["source_variant_records"][0]["display_name"] == "Navy / L"


# ===== 变种网格补齐：规格值里的重量/尺寸备注不能当成新规格 =====


def test_variant_grid_ignores_weight_note_in_axis_values() -> None:
    """「Style B, 15g」「Style B, 20g」是同一个款式，不能凑成两组网格。"""
    row = {
        "source_variant_records": [
            {"sku_id": "1", "attributes": {"颜色": "Dark Green", "款式": "Style A, 13g"}},
            {"sku_id": "2", "attributes": {"颜色": "Dark Green", "款式": "Style B, 15g"}},
            {"sku_id": "3", "attributes": {"颜色": "White", "款式": "Style B, 20g"}},
        ]
    }
    gaps = variant_grid_gaps(row)
    # 清理后款式只有 A / B 两个取值：应有 2×2 = 4 组，已导出 3 组，只缺 1 组。
    assert gaps["expected"] == 4
    assert gaps["present"] == 3
    assert gaps["missing_count"] == 1
    # 提示示例也要干净：不带「, 13g」这类重量尾巴。
    assert gaps["sample"] == ["White / Style A"]


def test_variant_grid_skips_axis_that_is_really_measurements() -> None:
    """剥不掉计量单位的轴不是规格维度：既不补齐也不标注。"""
    row = {
        "source_variant_records": [
            {"sku_id": "1", "attributes": {"颜色": "Red", "尺寸": "15g x 20cm"}},
            {"sku_id": "2", "attributes": {"颜色": "Blue", "尺寸": "20g x 25cm"}},
        ]
    }
    assert variant_grid_gaps(row) == {}


def test_sku_delete_can_be_restored_without_mutating_baseline() -> None:
    original = [
        {"sku_id": "1", "attributes": {"颜色": "蓝色 S"}, "image_url": "https://img.test/one.jpg"},
        {"sku_id": "2", "attributes": {"颜色": "红色 M"}},
    ]
    raw = {"source_variant_records": deepcopy(original)}
    expected_baseline = deepcopy(original)
    for record in expected_baseline:
        record["attributes"] = normalize_variant_attributes(record["attributes"])
    ProductProcessingService._apply_sku_changes(raw, {"2": "Red / M"}, ["蓝色 S"])
    assert raw["source_variant_records_all"] == expected_baseline
    assert raw["sku_name_deletes"] == ["1"]
    assert [r["sku_id"] for r in raw["source_variant_records"]] == ["2"]
    assert ProductProcessingService._unique_variant_values(raw) == ["红色", "M"]
    ProductProcessingService._apply_sku_changes(raw, {}, [])
    assert len(raw["source_variant_records"]) == 2
    assert "display_name" not in raw["source_variant_records"][1]
    raw["source_variant_records"][0]["attributes"]["颜色"] = "changed"
    assert raw["source_variant_records_all"] == expected_baseline
    assert original[0]["attributes"] == {"颜色": "蓝色 S"}


def test_sku_without_id_uses_same_normalized_keys_after_patch_and_summary(tmp_path) -> None:
    service = _sku_service(tmp_path)
    draft = service.create_draft({"source_type": "manual", "title": "No ID", "source_variant_records": [
        {"attributes": {"颜色": "蓝色 S"}}, {"attributes": {"颜色": "红色 M"}},
    ]})[0]
    saved = service.update_draft(draft["id"], {
        "sku_name_deletes": ["蓝色 S"], "sku_name_edits": {"蓝色 S": "Blue / S", "红色 M": "Red / M"},
    })
    raw = saved["raw_payload"]
    assert raw["source_variant_records_all"][0]["attributes"] == {"颜色": "蓝色", "尺码": "S"}
    assert raw["sku_name_deletes"] == ["蓝色/S"]
    assert raw["sku_name_edits"] == {"蓝色/S": "Blue / S", "红色/M": "Red / M"}
    summary = service._draft_summary(saved)["raw_payload"]
    for key in ("source_variant_records_all", "sku_name_deletes", "sku_name_edits"):
        assert summary[key] == raw[key]
    restored = service.update_draft(draft["id"], {"sku_name_deletes": []})
    assert len(restored["raw_payload"]["source_variant_records"]) == 2
    assert restored["raw_payload"]["source_variant_records"][0]["display_name"] == "Blue / S"
    service.repository.database.dispose()


def _sku_service(tmp_path):
    return ProductProcessingService(
        ProductProcessingRepository(create_database("sqlite:///:memory:")),
        ProductProcessingAssets(tmp_path / "assets"),
    )


def _sku_draft(service):
    return service.create_draft({
        "source_type": "manual", "title": "SKU product", "source_variant_records": [
            {"sku_id": "1", "attributes": {"Color": "Blue"}},
            {"sku_id": "2", "attributes": {"Color": "Red"}},
        ],
    })[0]


def test_sku_patch_omitted_fields_preserve_saved_state_and_summary(tmp_path) -> None:
    service = _sku_service(tmp_path)
    draft = _sku_draft(service)
    saved = service.update_draft(draft["id"], {"sku_name_edits": {"2": "Scarlet"}, "sku_name_deletes": ["1"]})
    saved_raw = deepcopy(saved["raw_payload"])
    renamed = service.update_draft(draft["id"], {"title": "Renamed", "precision_annotation": "precision"})
    for key in ("source_variant_records", "source_variant_records_all", "sku_name_edits", "sku_name_deletes"):
        assert renamed["raw_payload"][key] == saved_raw[key]
    restored = service.update_draft(draft["id"], {"sku_name_deletes": []})
    assert len(restored["raw_payload"]["source_variant_records"]) == 2
    assert restored["raw_payload"]["source_variant_records"][1]["display_name"] == "Scarlet"
    summary = service._draft_summary(restored)["raw_payload"]
    assert len(summary["source_variant_records_all"]) == 2
    assert summary["sku_name_edits"] == {"2": "Scarlet"}
    assert summary["sku_name_deletes"] == []
    service.repository.database.dispose()


@pytest.mark.parametrize("payload", [
    {"sku_name_deletes": ["1", "2"]}, {"sku_name_deletes": None},
    {"sku_name_edits": None}, {"source_variant_records_all": []},
    {"source_variant_records": []},
])
def test_invalid_sku_patch_rolls_back_all_changes(tmp_path, payload) -> None:
    service = _sku_service(tmp_path)
    draft = _sku_draft(service)
    with pytest.raises(ProductProcessingValidationError):
        service.update_draft(draft["id"], {"title": "Should not persist", **payload})
    assert service.get_draft(draft["id"]) == draft
    service.repository.database.dispose()


def test_sku_without_original_variants_keeps_natural_single_product(tmp_path) -> None:
    service = _sku_service(tmp_path)
    draft = service.create_draft({"source_type": "manual", "title": "Single"})[0]
    saved = service.update_draft(draft["id"], {"sku_name_edits": {}, "sku_name_deletes": []})
    assert not saved["raw_payload"].get("source_variant_records")
    service.repository.database.dispose()


def test_legacy_deleted_all_sku_is_not_recreated_as_natural_single(tmp_path, monkeypatch) -> None:
    service = _sku_service(tmp_path)
    draft = _sku_draft(service)
    raw = {**draft["raw_payload"], "source_variant_records": [], "sku_name_deletes": ["1", "2"]}
    service.repository.update_draft(draft["id"], {}, raw)
    with pytest.raises(ProductProcessingValidationError, match="历史 SKU"):
        service.update_draft(draft["id"], {"sku_name_deletes": []})
    with pytest.raises(ProductProcessingValidationError, match="没有保留"):
        service.process_drafts({"draft_ids": [draft["id"]], "preflight_only": True})
    processed = service._process_one(
        {"item_id": 1}, service.get_draft(draft["id"]), {}, False, task_id=1,
    )
    assert processed["status"] == "attention_required"
    assert processed["result"]["error_type"] == "sku_variants_deleted_all"
    assert processed["result"]["source_variants_deleted_all"] is True
    assert service.get_draft(draft["id"])["raw_payload"]["sku_name_deletes"] == ["1", "2"]
    service.repository.database.dispose()
