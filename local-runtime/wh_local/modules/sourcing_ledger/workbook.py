"""货源与利润台账的迁移文件（XLSX）读写。

导出的一张 sheet 就是「一行一个货源」的宽表，导入时按列名读回，
不在列的行不参与（用户可以用 Excel 改完再导回来）。
"""

from __future__ import annotations

import io
import json
from typing import Any, Iterable, Mapping, Sequence

# 列顺序即导出顺序；导入按表头名匹配，列序变了也能读。
_BASE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("skc", "货号"),
    ("title", "商品标题"),
    ("site", "站点"),
    ("site_code", "站点代码"),
    ("store_name", "店铺"),
    ("status", "台账状态"),
    ("market_skc_id", "平台SKC ID"),
    ("market_skc_code", "平台SKC编码"),
    ("original_min", "申报价(原)"),
    ("adjusted_min", "申报价(调整后)"),
    ("sku_count", "SKU数"),
    ("weight_kg", "重量(kg)"),
    ("source_url", "货源链接"),
    ("source_title", "货源标题"),
    ("shop_name", "货源店铺"),
    ("offer_id", "1688商品ID"),
    ("price_cny", "货源单价"),
    ("domestic_freight_cny", "国内运费"),
    ("source_note", "货源备注"),
    ("is_primary", "默认货源"),
    ("captured_at", "采集时间"),
)

# 已核价额外带 SKU 明细（JSON 字符串），导入时按它回填每条 SKU 申报价。
_DECLARED_COLUMN = ("declared_json", "SKU申报价明细(JSON)")

SHEET_PENDING = "未核价"
SHEET_PRICED = "已核价"


def _columns(migrate_mode: str) -> tuple[tuple[str, str], ...]:
    if migrate_mode == "priced":
        return (*_BASE_COLUMNS, _DECLARED_COLUMN)
    return _BASE_COLUMNS


def build_ledger_workbook_bytes(
    rows: Sequence[Mapping[str, Any]], *, migrate_mode: str = "all"
) -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    # openpyxl 默认带一张空 sheet，复用它当第一张，避免多一张 Sheet。
    first = True
    modes = [migrate_mode] if migrate_mode in {"pending", "priced"} else ["pending", "priced"]
    for mode in modes:
        sheet = workbook.active if first else workbook.create_sheet()
        first = False
        sheet.title = SHEET_PENDING if mode == "pending" else SHEET_PRICED
        columns = _columns(mode)
        sheet.append([label for _, label in columns])
        for row in rows:
            if mode == "pending" and row.get("priced"):
                continue
            if mode == "priced" and not row.get("priced"):
                continue
            sheet.append(
                [
                    _cell(row.get(key))
                    for key, _ in columns
                ]
            )
        sheet.freeze_panes = "A2"
    if first:  # 理论上不会发生：modes 至少一项
        workbook.active.title = SHEET_PENDING
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _cell(value: Any) -> Any:
    if isinstance(value, bool):
        return "是" if value else ""
    if value is None:
        return ""
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _header_index(sheet: Any) -> dict[str, int]:
    header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
    label_to_key = {label: key for key, label in (*_BASE_COLUMNS, _DECLARED_COLUMN)}
    index: dict[str, int] = {}
    for position, label in enumerate(header or ()):
        key = label_to_key.get(_text(label))
        if key:
            index[key] = position
    return index


def read_ledger_workbook(
    data: bytes, *, filename: str = "", migrate_mode: str = "auto"
) -> list[dict[str, Any]]:
    """读出所有 sheet 的迁移行（跳过表头，空货号行由调用方统计跳过）。"""
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    rows: list[dict[str, Any]] = []
    for sheet in workbook.worksheets:
        if migrate_mode in {"pending", "priced"}:
            wanted = SHEET_PENDING if migrate_mode == "pending" else SHEET_PRICED
            if _text(sheet.title) != wanted:
                continue
        index = _header_index(sheet)
        if "skc" not in index:
            continue
        for values in sheet.iter_rows(min_row=2, values_only=True):
            if values is None:
                continue
            row = {
                key: _text(values[position]) if position < len(values) else ""
                for key, position in index.items()
            }
            if not any(row.values()):
                continue
            row["is_primary"] = row.get("is_primary") == "是"
            row["declared_rows"] = _parse_declared(row.pop("declared_json", ""))
            rows.append(row)
    return rows


def _parse_declared(raw: str) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


__all__ = [
    "SHEET_PENDING",
    "SHEET_PRICED",
    "build_ledger_workbook_bytes",
    "read_ledger_workbook",
]
