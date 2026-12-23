"""User-configured weight limit shared by collection flows and draft-pool cards.

The setting lives in ``workbench_settings`` under :data:`WEIGHT_FILTER_KEY` as
``{"enabled": bool, "max_grams": float | null}`` so every module reading the
shared runtime database sees the same threshold. Collection skips products
whose captured weight exceeds the limit; products without any captured weight
are kept and get no weight tag.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

WEIGHT_FILTER_KEY = "weight_filter"
MAX_WEIGHT_GRAMS = 1_000_000.0  # 1000kg 上限保护
_UNITLESS_KG_BELOW = 2.0  # 无单位数值小于 2 视为千克（沿用采集链路约定）

_WEIGHT_TEXT_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>kg|mg|g|千克|公斤|毫克|克|斤|两)?",
    re.IGNORECASE,
)
_WEIGHT_KEY_RE = re.compile(
    r"(重量|毛重|净重|总重|单重|克重|weight|gross|net)", re.IGNORECASE
)

# 顶层重量文本字段（顺序无关，收集全部可用于取最大/最小）。
_WEIGHT_TEXT_KEYS = (
    "employee_action_weight_text",
    "weight_text",
    "weight",
    "item_weight",
    "itemWeight",
    "gross_weight",
    "net_weight",
    "packaging_weight",
    "package_weight",
    "single_weight",
    "unit_weight",
    "重量",
    "毛重",
    "净重",
    "克重",
)
# 顶层千克数值字段。
_WEIGHT_KG_KEYS = ("employee_action_weight_kg", "weight_kg", "item_weight_kg")


def _unit_factor(unit: str | None) -> float | None:
    if not unit:
        return None
    lowered = unit.casefold()
    if lowered in ("mg", "毫克"):
        return 0.001
    if lowered in ("g", "克"):
        return 1.0
    if lowered in ("kg", "千克", "公斤"):
        return 1000.0
    if lowered == "斤":
        return 500.0
    if lowered == "两":
        return 50.0
    return None


def _positive_finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def parse_weight_grams(value: Any) -> float | None:
    """Parse collected weight evidence (text or number) into grams.

    Text such as ``"重量 350g"`` / ``"0.5kg"`` / ``"1.2公斤"`` is converted by
    its unit. Unitless text follows the collection pipeline convention: values
    below 2 are treated as kilograms, larger values as grams.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = _positive_finite(value)
        if number is None:
            return None
        return number * 1000.0 if number < _UNITLESS_KG_BELOW else number
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _WEIGHT_TEXT_RE.search(text)
    if not match:
        return None
    number = _positive_finite(match.group("value"))
    if number is None:
        return None
    unit = match.group("unit")
    if unit:
        factor = _unit_factor(unit)
        if factor is None:
            return None
        return number * factor
    return number * 1000.0 if number < _UNITLESS_KG_BELOW else number


def _attribute_weight_grams(attributes: Any) -> list[float]:
    values: list[float] = []
    pairs: list[tuple[Any, Any]] = []
    if isinstance(attributes, Mapping):
        pairs = list(attributes.items())
    elif isinstance(attributes, (list, tuple)):
        for entry in attributes:
            if not isinstance(entry, Mapping):
                continue
            name = entry.get("name") or entry.get("label") or entry.get("key")
            pairs.append((name, entry.get("value")))
    for name, value in pairs:
        if not isinstance(name, str) or not _WEIGHT_KEY_RE.search(name):
            continue
        grams = parse_weight_grams(value)
        if grams is not None:
            values.append(grams)
    return values


def payload_weight_grams(payload: Any) -> list[float]:
    """Collect every accurate positive weight (grams) found in a payload."""
    if not isinstance(payload, Mapping):
        return []
    values: list[float] = []

    def add(grams: float | None) -> None:
        if grams is None or not math.isfinite(grams) or grams <= 0:
            return
        values.append(round(float(grams), 3))

    for key in _WEIGHT_TEXT_KEYS:
        if key in payload:
            add(parse_weight_grams(payload.get(key)))
    for key in _WEIGHT_KG_KEYS:
        if key in payload:
            number = _positive_finite(payload.get(key))
            if number is not None:
                add(number * 1000.0)
    employee_action = payload.get("employee_action_validation")
    if isinstance(employee_action, Mapping):
        add(parse_weight_grams(employee_action.get("weight_text")))
        number = _positive_finite(employee_action.get("weight_kg"))
        if number is not None:
            add(number * 1000.0)
    for attributes_key in ("source_attributes", "attributes"):
        values.extend(_attribute_weight_grams(payload.get(attributes_key)))

    variants = payload.get("source_variant_records")
    if isinstance(variants, (list, tuple)):
        for variant in variants:
            if not isinstance(variant, Mapping):
                continue
            number = _positive_finite(variant.get("weight_kg"))
            if number is not None:
                add(number * 1000.0)
            add(parse_weight_grams(variant.get("weight_text")))
            shipping = variant.get("shipping_package")
            if isinstance(shipping, Mapping):
                add(_positive_finite(shipping.get("weight_g")))

    package_records = payload.get("shipping_package_records")
    if isinstance(package_records, (list, tuple)):
        for record in package_records:
            if not isinstance(record, Mapping):
                continue
            add(_positive_finite(record.get("weight_g")))
    return values


def payload_max_weight_grams(payload: Any) -> float | None:
    values = payload_weight_grams(payload)
    return max(values) if values else None


def format_weight_grams(grams: float) -> str:
    """Render grams the way operators expect: ``350g`` / ``1.2kg``."""
    value = float(grams)
    if value >= 1000:
        text = f"{round(value / 1000.0, 3):.3f}".rstrip("0").rstrip(".")
        return f"{text}kg"
    text = f"{round(value, 1):.1f}".rstrip("0").rstrip(".")
    return f"{text}g"


def payload_weight_label(payload: Any) -> str | None:
    """Weight tag for draft cards; ``None`` when no accurate weight exists."""
    values = payload_weight_grams(payload)
    if not values:
        return None
    low = min(values)
    high = max(values)
    if abs(high - low) <= max(1.0, high * 0.001):
        return format_weight_grams(high)
    return f"{format_weight_grams(low)}~{format_weight_grams(high)}"


def _normalize_limit_value(max_grams: Any) -> float | None:
    number = _positive_finite(max_grams)
    if number is None:
        return None
    if number > MAX_WEIGHT_GRAMS:
        raise ValueError(f"重量上限不能超过 {format_weight_grams(MAX_WEIGHT_GRAMS)}")
    return round(number, 3)


def _decode_settings(value_json: Any) -> dict[str, Any]:
    default: dict[str, Any] = {"enabled": False, "max_grams": None}
    if not value_json:
        return default
    try:
        data = json.loads(value_json)
    except (TypeError, ValueError):
        return default
    if not isinstance(data, Mapping):
        return default
    try:
        max_grams = _normalize_limit_value(data.get("max_grams"))
    except ValueError:
        max_grams = None
    enabled = bool(data.get("enabled")) and max_grams is not None
    return {"enabled": enabled, "max_grams": max_grams}


def read_weight_filter(database_path: str | Path | None) -> dict[str, Any]:
    """Read the saved weight filter settings; default disabled when absent."""
    default: dict[str, Any] = {"enabled": False, "max_grams": None}
    if not database_path:
        return default
    path = Path(database_path)
    if not path.exists():
        return default
    try:
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            row = conn.execute(
                "SELECT value_json FROM workbench_settings WHERE key = ?",
                (WEIGHT_FILTER_KEY,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return default
    if not row:
        return default
    return _decode_settings(row[0])


def active_weight_limit(database_path: str | Path | None) -> float | None:
    """Return the enabled limit in grams, or ``None`` when filtering is off."""
    settings = read_weight_filter(database_path)
    if settings["enabled"] and settings["max_grams"]:
        return float(settings["max_grams"])
    return None


def save_weight_filter(
    database_path: str | Path,
    *,
    enabled: bool,
    max_grams: float | None,
    actor_id: str = "local",
) -> dict[str, Any]:
    number = _normalize_limit_value(max_grams)
    if enabled and number is None:
        raise ValueError("请输入大于 0 的重量上限")
    enabled = bool(enabled)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    value_json = json.dumps(
        {"enabled": enabled, "max_grams": number}, ensure_ascii=False, sort_keys=True
    )
    from .db import transaction

    with transaction(Path(database_path)) as conn:
        conn.execute(
            """
            INSERT INTO workbench_settings(key, value_json, updated_by, updated_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (WEIGHT_FILTER_KEY, value_json, actor_id, now),
        )
        conn.execute(
            """
            INSERT INTO action_logs(actor_id, action, target_type, target_id, request_json, result_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_id,
                "weight_filter.save",
                "weight_filter",
                WEIGHT_FILTER_KEY,
                json.dumps({"enabled": enabled, "max_grams": number}, ensure_ascii=False),
                json.dumps({"ok": True}, ensure_ascii=False),
                now,
            ),
        )
    return {"enabled": enabled, "max_grams": number, "updated_at": now}


def weight_limit_violation(
    payload: Any, max_grams: float | None
) -> dict[str, Any] | None:
    """Return violation details when the captured weight exceeds the limit."""
    if not max_grams or not math.isfinite(float(max_grams)) or float(max_grams) <= 0:
        return None
    limit = float(max_grams)
    heaviest = payload_max_weight_grams(payload)
    if heaviest is None or heaviest <= limit:
        return None
    return {
        "grams": heaviest,
        "display": format_weight_grams(heaviest),
        "limit_grams": limit,
        "limit_display": format_weight_grams(limit),
    }


def weight_limit_message(payload: Any, max_grams: float | None) -> str | None:
    violation = weight_limit_violation(payload, max_grams)
    if not violation:
        return None
    return f"商品重量 {violation['display']} 超过上限 {violation['limit_display']}，已跳过"
