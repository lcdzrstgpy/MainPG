from __future__ import annotations

import csv
import math
import os
import re
import threading
from collections.abc import Mapping
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

from .image_slots import apply_slot_overrides
from .policy import is_safe_external_url
from .sku_availability import featured_sku_source_url, keep_featured_auto_source
from .variant_axes import COLOR_AXIS_NAMES, SPLIT_SIZE_AXIS_NAME, axis_key, split_color_size
from ....shared.miaoshou_workbook import (
    DEFAULT_SHIP_DAYS,
    MS_KIND_APPAREL,
    MS_KIND_GENERAL,
    MS_KIND_OPTIONS,
    MS_TEMPLATE_DIR,
    MS_TEMPLATE_FILES,
    miaoshou_row_values,
    write_miaoshou_workbook,
)


# 店小秘导入默认值（对齐原型 native_product_engine 常量）；发货时效默认值见共享模块。
DECLARED_PRICE_MULTIPLIER = 4
DECLARED_PRICE_MIN_CNY = 150.0
DXM_STOCK_MIN = 0
DXM_STOCK_MAX = 999999
# 外包装形状/类型：店小秘 POP Temu 模板（51 列）限定可选值
#   外包装形状：不规则 / 长方体 / 圆柱体
#   外包装类型：硬包装 / 软包装+硬物 / 软包装+软物
# 按包裹画像推断：刚性容器（箱/盒/瓶/杯/罐）→ 长方体 + 硬包装；
# 工具类硬物 → 不规则 + 软包装+硬物；其余软物/服饰/饰品 → 不规则 + 软包装+软物。
_PACKAGE_EXPORT_BY_PROFILE = {
    "rigid_container": ("长方体", "硬包装"),
    "compact_tool": ("不规则", "软包装+硬物"),
}
_PACKAGE_EXPORT_DEFAULT = ("不规则", "软包装+软物")

# 变种规格轴名称本地映射（对齐原型 §8.2：映射为 Color/Size/Pack/Style/Capacity 等店小秘规格轴）
_VARIANT_AXIS_NAMES = {
    "规格": "Style",
    "规格分类": "Style",
    "规格型号": "Model",
    "款式": "Style",
    "样式": "Style",
    "颜色": "Color",
    "颜色分类": "Color",
    "颜色名称": "Color",
    "尺寸": "Size",
    "尺码": "Size",
    "型号": "Model",
    "材质": "Material",
    "材料": "Material",
    "图案": "Pattern",
    "套装": "Pack",
    "数量": "Quantity",
    "容量": "Capacity",
    "包装": "Packaging",
    "高度": "Height",
    "长度": "Length",
    "宽度": "Width",
    "形状": "Shape",
}

# ===== 变种属性清洗/校验层（导出店小秘前） =====
# 采集会把页面级元数据（品牌/评分/运费/支付方式/导航/整段商品描述）和技术字段
# （iconUrl/moduleId 等页面模块字段、URL 类值）误当成变种属性名或值。此清洗层在生成
# 店小秘模板行前剔除这些噪音，避免导入后出现「奇奇怪怪」的变种行。
# 仅剔除明显噪音；未识别的一律保留（宁缺勿滥）。

# 噪音属性名：绝不作为店小秘变种规格轴（平台系统字段、导购元数据、纯数字 ID）。
_NOISE_NAME_RE = re.compile(
    r"^(?:(?-i:is[A-Z])\w*|brand|sold.?by|afterpay|klarna|import|arrows|from|pre.?discount|"
    r"icon|iconurl|icon_url|img|image|imageurl|image_url|pic|picture|photo|thumb|thumbnail|cover|logo|"
    r"url|link|href|src|module|moduleid|module_id|component|componentid|component_id|"
    r"biztype|biz_type|template|templateid|template_id|scene|sceneid|track|trackid|track_id|"
    r"品[类牌]|链接|平台|来源|图片|推荐|评分|评价|已售|库存|客服|运费|免运费)$",
    re.IGNORECASE,
)
_NOISE_NUMERIC_NAME_RE = re.compile(r"^\d+$")

# 平台页面数据里的技术字段名（驼峰命名）：Temu 规格模块 JSON 的 iconUrl / moduleId，
# 以及各平台页面数据里的 xxxId / xxxUrl / xxxIcon 等。真实规格轴只可能是中文或首字母
# 大写的英文（Color / Size / Style），不会长成这样。
_TECH_FIELD_NAME_RE = re.compile(r"^[a-z][a-zA-Z0-9]*[A-Z][a-zA-Z0-9]*$")

# 噪音属性值：命中即整对剔除（这些是页面元数据，不是真实变种选项）。
_NOISE_VALUE_RE = re.compile(
    r"no\s+import\s+fees?|"  # No import fees
    r"\bbrand\b\s*[:：]?|"  # Brand: JODIMACH / Brand
    r"out\s+of\s+\d+(?:\.\d+)?\s*stars?|"  # 4.8 out of 5 stars
    r"\d+(?:\.\d+)?\s+stars?\s+out\s+of\s*\d+|\d+(?:\.\d+)?\s*star\s+rating|"  # 5.0 stars out of 5 / 5.0 Star Rating
    r"afterpay|klarna|"  # Afterpay 211 / Klarna
    r"arrows|"  # common arrows / common_arrows
    r"sold\s+by\b|"  # Sold by
    r"^from$|"  # From（元数据）
    r"pre[- ]?discount|"  # Pre-Discount Price
    r"https?://|"  # 图片/跳转链接等 URL 元数据
    r"no\s+additional\s+variants",  # No Additional Variants
    re.IGNORECASE,
)

# 链接/资源类值：页面字段值被误当规格值时，通常是 URL、图片资源名或平台模块类型常量
# （如 Temu 规格模块的 iconUrl → https://…/bed4486c-….gif、moduleId → set_spec_module）。
_URL_LIKE_VALUE_RE = re.compile(
    r"(?:://|^//|^www\.)"  # 带协议/协议相对的链接、裸域名
    r"|\.(?:jpe?g|png|gif|webp|avif|bmp|svg|ico)(?:[?#]|$)"  # 图片资源扩展名
    r"|^[a-z][a-z0-9_]*_module$",  # 模块类型常量，如 set_spec_module
    re.IGNORECASE,
)

# 纯重量值（如 100 grams / 50克）：若出现在非重量/容量轴上，属采集错位（如 Color → 100 grams）。
_WEIGHT_VALUE_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:g|grams?|克|kg|千克)$", re.IGNORECASE)
# 可承载纯重量值的轴（容量/数量/套装/重量）；其余视觉/型号/尺寸轴出现纯重量均视为噪音。
_WEIGHT_TOLERANT_AXES = {"Capacity", "Quantity", "Pack", "Packaging", "Weight"}

# 商品描述/优惠说明：以「数量+单位」开头明显是商品描述，或含多子句的营销/福利文本。
_START_COUNT_UNIT_RE = re.compile(
    r"^\s*\d+(?:\.\d+)?\s*(?:pc|pcs|piece|pieces|inch|in|cm|mm|只|支|个|件)\b", re.IGNORECASE
)


def _variant_axis_name(name_text: str) -> str:
    return _VARIANT_AXIS_NAMES.get(name_text, name_text)


# 可识别的真实规格轴：中文轴名 + 归一化后的英文轴名（clean_variant_attributes 会先本地映射）。
_KNOWN_SPEC_AXIS_NAMES = frozenset(_VARIANT_AXIS_NAMES) | frozenset(_VARIANT_AXIS_NAMES.values())


def _is_known_spec_axis(name_text: str) -> bool:
    """属性名是否为可导出的真实规格轴（颜色/尺寸/款式/容量/材质…）。

    供商品级属性兜底使用：只有真实规格轴才允许当成变种维度；页面模块字段
    （iconUrl/moduleId）与参数表字段（品牌/产地/品类）都不是规格轴。
    """
    return str(name_text or "").strip() in _KNOWN_SPEC_AXIS_NAMES


def _is_variant_value_noise(name: str, value: str) -> bool:
    """判定某一个（规格轴名, 属性值）是否为采集噪音，命中即应剔除整对。"""
    if _NOISE_VALUE_RE.search(value) or _URL_LIKE_VALUE_RE.search(value):
        return True
    if (
        _NOISE_NAME_RE.match(name)
        or _NOISE_NUMERIC_NAME_RE.match(name)
        or _TECH_FIELD_NAME_RE.match(name)
    ):
        return True
    axis = _variant_axis_name(name)
    if _WEIGHT_VALUE_RE.match(value) and axis not in _WEIGHT_TOLERANT_AXES:
        return True
    if _is_description_like(value):
        return True
    return False


def _is_description_like(value: str) -> bool:
    if len(value) > 90:
        return True
    if _START_COUNT_UNIT_RE.match(value) and len(value) > 40:
        return True
    # 含多个逗号且较长的文本，多为商品描述/福利说明（产品级属性列表、营销文案等）
    if len(value) > 40 and value.count(",") >= 2:
        return True
    return False


def clean_variant_attributes(attributes: Any) -> list[tuple[str, str]]:
    """把来源变种属性清洗为店小秘可用的 (规格轴名, 属性值) 列表（保持原顺序）。

    兼容 dict / list[dict] / list[tuple] 三种来源形态；剔除噪音名称/值，规格轴名本地化。
    """
    if isinstance(attributes, dict):
        items = list(attributes.items())
    elif isinstance(attributes, list):
        items = []
        for entry in attributes:
            if isinstance(entry, dict):
                items.append((entry.get("name"), entry.get("value")))
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                items.append((entry[0], entry[1]))
    else:
        return []
    cleaned: list[tuple[str, str]] = []
    for name, value in items:
        name_text = str(name or "").strip()
        value_text = str(value or "").strip()
        if not name_text or not value_text:
            continue
        if _is_variant_value_noise(name_text, value_text):
            continue
        # 「颜色=蓝色 S」这类把尺码写进颜色选项的采集数据，导出前拆成颜色 + 尺码两轴，
        # 否则店小秘只得到 Color: 蓝色 S，没有 Size 轴，导入后无法按尺码拆分。
        if axis_key(name_text) in COLOR_AXIS_NAMES:
            split = split_color_size(value_text)
            if split:
                cleaned.append((_variant_axis_name(name_text), split[0]))
                cleaned.append((_variant_axis_name(SPLIT_SIZE_AXIS_NAME), split[1]))
                continue
        cleaned.append((_variant_axis_name(name_text), value_text))
    return cleaned


def is_variant_value_noise(name: Any, value: Any) -> bool:
    """公开判定：一个（规格轴名, 属性值）对是否为采集噪音。

    供导出前清洗（clean_variant_attributes）与翻译前收集（service 层）共同复用，
    确保「不提交 AI 翻译 + 不写入导出行」两处对噪音的判断保持一致。
    """
    name_text = str(name or "").strip()
    value_text = str(value or "").strip()
    if not name_text or not value_text:
        return False
    return _is_variant_value_noise(name_text, value_text)


HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "title": ("标题", "商品标题", "商品名称", "产品标题", "title", "name"),
    "skc": ("SKC", "skc", "商品ID", "商品编号"),
    "sku": ("SKU", "sku", "产品货号", "货号"),
    "category": ("类目", "分类", "category"),
    "image_url": ("缩略图链接", "主图 URL", "主图URL", "主图", "图片", "image_url"),
    "source_url": ("链接", "来源", "商品链接", "source_url", "product_link"),
    "price": ("价格", "售价", "最低价格", "建议售价", "price", "price_cny"),
    "description": ("描述", "商品描述", "description"),
    "weight_text": ("*重量（g）", "重量（g）", "*重量(g)", "重量(g)", "重量", "净重"),
    "length_cm": ("*长（cm）", "长（cm）", "*长(cm)", "长(cm)", "长度（cm）", "长"),
    "width_cm": ("*宽（cm）", "宽（cm）", "*宽(cm)", "宽(cm)", "宽度（cm）", "宽"),
    "height_cm": ("*高（cm）", "高（cm）", "*高(cm)", "高(cm)", "高度（cm）", "高"),
}


def _is_http_url(value: Any) -> bool:
    """店小秘图片列只接受无凭据、非本机/内网的公开 HTTP(S) 地址。"""
    return is_safe_external_url(str(value or "").strip())


def _http_urls(values: Any) -> list[str]:
    return [str(value).strip() for value in (values or []) if _is_http_url(value)]


def variant_export_key(record: Mapping[str, Any]) -> str:
    """变种在导出侧的稳定标识，与预检前端 variantKey 保持同口径。

    前端取 ``String(sku_id || source_sku_id || 属性值拼接)``；这里保持一致，
    使预检侧「排除该 SKU」的键能准确命中导出行。
    """
    sku_id = str(record.get("sku_id") or record.get("source_sku_id") or "").strip()
    if sku_id:
        return sku_id
    attributes = record.get("attributes")
    if isinstance(attributes, Mapping):
        return "/".join(str(value) for value in attributes.values() if value)
    return ""


def _excluded_variant_keys(row: Mapping[str, Any]) -> set[str]:
    preview_overrides = row.get("preview_overrides") or {}
    if not isinstance(preview_overrides, Mapping):
        return set()
    raw = preview_overrides.get("excluded_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return set()
    return {str(value or "").strip() for value in raw if str(value or "").strip()}


# 变种网格补齐上限：真实规格网格是「颜色 × 尺码」这类小矩阵，超过这个量级说明
# 采集到的属性并非真实规格轴（或数据异常），宁可原样导出，也不生成几百行垃圾 SKU。
MAX_GRID_FILL_COMBOS = 200


# 计量单位：先长后短，避免「inches」被当成「in」、「grams」被当成「g」。
# 拉丁字母单位后加 (?![a-z])，防止 "inches" / "grams" 这类词尾被误判。
_GRID_MEASURE_UNIT = (
    r"(?:kilograms?|kgs?|kg|milligrams?|mgs?|mg|grams?|g|克|千克|公斤|斤|两|"
    r"pounds?|lbs?|lb|ounces?|oz|millilit(?:er|re)s?|mls?|ml|毫升|"
    r"centimet(?:er|re)s?|cms?|cm|millimet(?:er|re)s?|mms?|mm|"
    r"inches?|inch|in|英寸|寸)"
)

# 规格值尾部混进的重量/尺寸备注（「Style C, 18g」「B款式 15克」）不是规格轴，
# 不剥掉会把同一个款式拆成多个取值，凭空多出一个「应有 N 组」的假缺口。
_GRID_NOISE_SUFFIX = re.compile(
    r"(?:[\s,，;；/·:：\-]*\d+(?:\.\d+)?\s*" + _GRID_MEASURE_UNIT + r"(?![a-z]))[\s.。]*$",
    re.IGNORECASE,
)

# 一条取值里出现两处以上计量（「15g x 20cm」）说明这条轴是尺寸/重量描述，
# 不是规格维度，按它凑网格只会生成语义垃圾的 SKU。
_GRID_NOISE_ANY = re.compile(
    r"\d+(?:\.\d+)?\s*" + _GRID_MEASURE_UNIT + r"(?![a-z])",
    re.IGNORECASE,
)


def _grid_axis_text(value: Any) -> str:
    """规格轴取值去掉尾部括号说明与重量/尺寸备注后的展示文本。"""
    text = str(value or "").strip()
    text = re.sub(r"[（(][^（()）]*[)）]\s*$", "", text).strip()
    current = text
    while True:
        stripped = _GRID_NOISE_SUFFIX.sub("", current).strip()
        if stripped == current:
            # 整个取值就是计量本身（「30CM」）：保留原值，别把合法轴抹成空串。
            return current or text
        current = stripped


def _grid_axis_is_dimension_blob(value: Any) -> bool:
    """取值里带两处以上计量单位：这条轴是尺寸/重量描述，不做补齐也不做标注。"""
    return len(_GRID_NOISE_ANY.findall(str(value or ""))) >= 2


def _grid_value_key(value: Any) -> str:
    """网格比较键：忽略空白、尾部括号说明与重量/尺寸备注。"""
    return re.sub(r"\s+", "", _grid_axis_text(value)).casefold()


def _grid_export_axis_values(
    row: Mapping[str, Any],
    record: Mapping[str, Any],
    translations: Mapping[str, Any],
) -> list[tuple[str, str]]:
    """变种记录 → 导出用的（规格轴名, 导出值）列表，口径与 _dxm_single_export_row 一致。"""
    values = [
        (name_text, translations.get(value_text, value_text))
        for name_text, value_text in clean_variant_attributes(record.get("attributes"))
    ]
    if not values:
        for name_text, value_text in clean_variant_attributes(row.get("source_attributes")):
            if not _is_known_spec_axis(name_text):
                continue
            values.append((name_text, translations.get(value_text, value_text)))
            if len(values) >= 2:
                break
    return values[:2]


def _variant_grid_analysis(row: Mapping[str, Any]) -> dict[str, Any]:
    """分析「变种属性值一 × 变种属性值二」网格是否完整。

    店小秘按两个规格轴的全部取值做笛卡尔积来识别规格商品：导出行组合数少于这个
    笛卡尔积时会报 ``SKU quantity and specification product do not match``。
    采集丢数据、或预检侧删掉某些 SKU，都会在网格里留下缺口。

    返回空 dict 表示不适用（无变种 / 只有一个规格轴 / 各记录规格轴不一致 /
    有人改过规格显示名 / 网格规模异常），此时不做补齐也不做标注。
    """
    records = [
        item for item in (row.get("source_variant_records") or []) if isinstance(item, Mapping)
    ]
    if len(records) < 2:
        return {}
    translations = row.get("variant_value_translations")
    if not isinstance(translations, Mapping):
        translations = {}
    excluded = _excluded_variant_keys(row)
    axis_names: tuple[str, str] | None = None
    order1: list[tuple[str, str]] = []
    order2: list[tuple[str, str]] = []
    seen1: set[str] = set()
    seen2: set[str] = set()
    all_combos: set[tuple[str, str]] = set()
    for removed in row.get("source_variant_deleted_records") or []:
        values = _grid_export_axis_values(row, removed, translations)
        if len(values) == 2:
            all_combos.add((_grid_value_key(values[0][1]), _grid_value_key(values[1][1])))
    exported_combos: set[tuple[str, str]] = set()
    for record in records:
        # 人工改过规格显示名的记录，导出时两个值都会写成该显示名，网格口径已失真。
        if str(record.get("display_name") or "").strip():
            return {}
        values = _grid_export_axis_values(row, record, translations)
        if len(values) < 2:
            return {}
        names = (values[0][0], values[1][0])
        if axis_names is None:
            axis_names = names
        elif names != axis_names:
            return {}
        key1 = _grid_value_key(values[0][1])
        key2 = _grid_value_key(values[1][1])
        if not key1 or not key2:
            return {}
        # 一条取值里带两处以上计量（「15g x 20cm」）：这条轴是尺寸/重量描述，
        # 按它凑网格只会生成语义垃圾的 SKU，直接放弃补齐与标注。
        if _grid_axis_is_dimension_blob(values[0][1]) or _grid_axis_is_dimension_blob(values[1][1]):
            return {}
        if key1 not in seen1:
            seen1.add(key1)
            order1.append((key1, values[0][1]))
        if key2 not in seen2:
            seen2.add(key2)
            order2.append((key2, values[1][1]))
        all_combos.add((key1, key2))
        if not (excluded and variant_export_key(record) in excluded):
            exported_combos.add((key1, key2))
    expected = len(order1) * len(order2)
    if expected <= 1 or expected > MAX_GRID_FILL_COMBOS:
        return {}
    missing: list[tuple[str, str, bool]] = []
    for key1, value1 in order1:
        for key2, value2 in order2:
            if (key1, key2) in exported_combos:
                continue
            missing.append((value1, value2, (key1, key2) in all_combos))
    if not missing:
        return {}
    return {
        "axis1": axis_names[0] if axis_names else "",
        "axis2": axis_names[1] if axis_names else "",
        "expected": expected,
        "present": len(exported_combos),
        "missing": missing,
    }


def variant_grid_gaps(row: Mapping[str, Any]) -> dict[str, Any]:
    """预检页标注用摘要：变种网格缺多少组、缺哪些（无缺口返回空 dict）。

    与导出补齐共用 ``_variant_grid_analysis``，保证「界面提示的组数」与
    「表格实际补齐的组数」永远一致。
    """
    analysis = _variant_grid_analysis(row)
    if not analysis:
        return {}
    missing = analysis["missing"]
    return {
        "axis1": analysis["axis1"],
        "axis2": analysis["axis2"],
        "expected": int(analysis["expected"]),
        "present": int(analysis["present"]),
        "missing_count": len(missing),
        "excluded_count": sum(1 for item in missing if item[2]),
        "sample": [f"{_grid_axis_text(value1)} / {_grid_axis_text(value2)}" for value1, value2, _ in missing[:3]],
    }


def _grid_variant_sku(base: str, value1: str, value2: str, used: set[str]) -> str:
    """给补齐行生成唯一 SKU 货号：货号-值一-值二；纯中文规格值用序号保证唯一。"""
    parts = [base] if base else []
    for value in (value1, value2):
        slug = re.sub(r"[^0-9A-Za-z]+", "", str(value or ""))[:16]
        if slug:
            parts.append(slug)
    if len(parts) == (1 if base else 0):
        parts.append(f"V{len(used) + 1}")
    candidate = "-".join(parts) or "SKU"
    suffix = 2
    while candidate in used:
        candidate = "-".join([*parts, str(suffix)])
        suffix += 1
    used.add(candidate)
    return candidate


def _fill_variant_grid(row: dict[str, Any], exported: list[list[Any]]) -> list[list[Any]]:
    """按「属性值一 × 属性值二」补齐缺口组合（店小秘要求规格网格完整）。

    补齐行克隆同一「属性值一」（同色）的已有行：价格、尺寸、重量、图片全部沿用，
    只替换属性值二与 SKU 货号。预检侧删掉的变种也会补回（否则网格仍不完整、
    店小秘照样拒收），但库存置 0，避免把已删除的规格重新上架。
    """
    analysis = _variant_grid_analysis(row)
    if not analysis or not exported:
        return exported
    used_skus = {str(item[10] or "").strip() for item in exported}
    base = str(row.get("skc") or row.get("sku") or "").strip()
    filled = list(exported)
    mode = str((row.get("preview_overrides") or {}).get("variant_image_mode") or "auto").strip().lower()
    featured_auto = keep_featured_auto_source(row, mode)
    for value1, value2, was_excluded in analysis["missing"]:
        template = next(
            (item for item in exported if _grid_value_key(item[5]) == _grid_value_key(value1)),
            exported[0],
        )
        new_row = list(template)
        if featured_auto:
            # 规格轴顺序不保证颜色在第一轴。补齐行没有自己的图，不能继承模板行的图。
            new_row[8] = ""
        new_row[5] = value1
        new_row[7] = value2
        if was_excluded:
            new_row[24] = 0
        new_row[10] = _grid_variant_sku(base, value1, value2, used_skus)
        filled.append(new_row)
    return filled


def _variant_source_image_usable(row: Mapping[str, Any]) -> bool:
    """auto 策略下是否可用该 SKU 的规格原图（由服务层解析后随行下发）。

    ``sku_source_usable`` 仅在「可用性判断明确判定干净且结论未失效」时为 True；
    缺失该键（老数据 / 非 auto 路径）一律 False，保证保守回退。
    """
    return bool(row.get("sku_source_usable"))


def _variant_image_override_url(
    row: Mapping[str, Any], variant: Mapping[str, Any] | None
) -> str:
    """取该 SKU 在预检侧被明确替换后的规格图公网地址（未替换返回空串）。

    ``variant_image_overrides`` 的原始值可能是预览资产 ID 或 http(s) 地址；
    finalize/妙手导出在 ``_export_rows`` 里已统一解析成 ``variant_image_urls``。
    """
    if variant is None:
        return ""
    key = variant_export_key(variant)
    if not key:
        return ""
    preview_overrides = row.get("preview_overrides") or {}
    if not isinstance(preview_overrides, Mapping):
        return ""
    resolved = preview_overrides.get("variant_image_urls") or {}
    if isinstance(resolved, Mapping):
        url = str(resolved.get(key) or "").strip()
        if _is_http_url(url):
            return url
    return ""


def require_final_public_image_urls(values: list[str]) -> list[str]:
    """Fail closed when a final workbook still contains a local/private image."""
    normalized = [str(value or "").strip() for value in values]
    if any(
        not value.lower().startswith("https://") or not is_safe_external_url(value)
        for value in normalized
    ):
        raise ValueError("final workbook images must be public HTTPS URLs")
    return normalized


def read_product_workbook(filename: str, content: bytes) -> list[dict[str, Any]]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        return _read_csv(content)
    if suffix not in {".xlsx", ".xlsm"}:
        raise ValueError("only .xlsx, .xlsm or .csv product files are supported")
    # openpyxl 的 import 成本约 1 秒，不该压在冷启动上（2026-10-20 实测 6.3s 启动里占 1s）
    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    sheet = workbook.active
    iterator = sheet.iter_rows(values_only=True)
    try:
        headers = [_clean_header(value) for value in next(iterator)]
    except StopIteration as exc:
        raise ValueError("uploaded product workbook is empty") from exc
    rows: list[dict[str, Any]] = []
    for row_number, values in enumerate(iterator, start=2):
        raw = {headers[index]: value for index, value in enumerate(values) if index < len(headers) and headers[index]}
        if not any(value not in (None, "") for value in raw.values()):
            continue
        rows.append(_normalize_row(raw, row_number))
    workbook.close()
    return rows


# 店小秘导入模板列（与原型程序 native_product_engine.DXM_COLUMNS 一致）
DXM_COLUMNS = [
    "*产品标题",
    "*英文标题",
    "产品描述",
    "产品货号",
    "*变种属性名称一",
    "*变种属性值一",
    "变种属性名称二",
    "变种属性值二",
    "预览图",
    "*申报价格\n(店铺币种)",
    "SKU货号",
    "*长（cm）",
    "*宽（cm）",
    "*高（cm）",
    "*重量（g）",
    "识别码类型",
    "识别码",
    "站外产品链接",
    "*轮播图",
    "*产品素材图",
    "外包装形状",
    "外包装类型",
    "外包装图片",
    "建议售价（USD）",
    "库存",
    "发货时效（天）",
]

# 新版店小秘 POP Temu 模板（51 列）在 26 列之后新增的媒体/说明书字段，我们不产出，导出留空。
DXM_PRODUCT_MEDIA_COLUMNS = [
    "是否定制品",
    "产品视频url",
    "描述视频url",
    "产品说明书",
    "说明书语种",
]

DXM_SKU_CLASSIFICATION_COLUMNS = [
    "SKU分类类型",
    "SKU分类数量",
    "SKU分类单位",
    "是否独立包装",
    "单品净含量",
    "单品净含量单位",
    "内计共含件数",
    "是否同品",
    "总净含量",
    "总净含量单位",
    "包装清单",
]

# 新版模板尾部新增的敏感属性/产地等字段，我们不产出，导出留空。
DXM_SENSITIVE_COLUMNS = [
    "包装清单数量",
    "是否敏感属性",
    "敏感属性值",
    "储电容量",
    "刀具长度",
    "刀刃角度",
    "液体容量",
    "来源URL",
    "产地",
]


def create_result_workbook(rows: list[dict[str, Any]], destination: Path) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "店小秘导入"
    sheet.append(
        DXM_COLUMNS
        + DXM_PRODUCT_MEDIA_COLUMNS
        + DXM_SKU_CLASSIFICATION_COLUMNS
        + DXM_SENSITIVE_COLUMNS
    )
    for row in rows:
        for export_row in _dxm_export_rows(row):
            sheet.append(export_row)
    sheet.freeze_panes = "A2"
    for index, width in enumerate((36, 36, 60, 18, 14, 16, 14, 16, 45, 14, 18, 12, 12, 12, 14, 12, 16, 45, 60, 60, 14, 14, 45, 14, 10, 12), start=1):
        sheet.column_dimensions[_column_letter(index)].width = width
    destination.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(destination)


def _dxm_export_rows(row: dict[str, Any]) -> list[list[Any]]:
    """店小秘模板按 SKU 逐行输出：每个来源变种一行，无变种时输出单行。

    店小秘以「变种属性名称+值组合」识别 SKU：来源 1688 数据里同一规格组合可能对应多个
    SKU 货号（价格/库存不同），逐行全量导出会被判定为重复行导致整行拒绝
    （对齐交接文档 §8.4“每个导出规格组合唯一”）。因此按导出的属性组合去重，仅保留首行。
    """
    variant_records = row.get("source_variant_records") or []
    records = [item for item in variant_records if isinstance(item, dict)]
    if not records:
        if row.get("source_variants_deleted_all"):
            raise ValueError("没有保留的 SKU，请先恢复规格或重新采集")
        return [_dxm_single_export_row(row, None)]
    # 预检侧整行剔除的 SKU 规格：该变种不产生任何导出行（商品仍保留其余变种）。
    excluded = _excluded_variant_keys(row)
    exported: list[list[Any]] = []
    seen: set[tuple[Any, Any, Any, Any]] = set()
    for record in records:
        if excluded and variant_export_key(record) in excluded:
            continue
        values = _dxm_single_export_row(row, record)
        # 变种属性名一/值一 + 属性名二/值二（export 行第 4~7 列）
        variant_key = (values[4], values[5], values[6], values[7])
        if variant_key in seen:
            continue
        seen.add(variant_key)
        exported.append(values)
    # 有变种记录时不再回退单行：全部被剔除意味着该商品不出现任何行。
    # 导出前按「属性值一 × 属性值二」补齐缺口组合，否则店小秘会以
    # 「SKU quantity and specification product do not match」整单拒收。
    return _fill_variant_grid(row, exported)


def _dxm_single_export_row(row: dict[str, Any], variant: dict[str, Any] | None) -> list[Any]:
    # 预检覆盖（precheck 页保存的标题/描述/图片/核心字段，用户可改可不改，默认保留生成结果）
    preview_overrides = row.get("preview_overrides") or {}
    if not isinstance(preview_overrides, dict):
        preview_overrides = {}
    core_fields = preview_overrides.get("core_fields") or {}
    if not isinstance(core_fields, dict):
        core_fields = {}
    override_carousel = _http_urls(preview_overrides.get("carousel_images"))
    slot_overrides = preview_overrides.get("image_slot_overrides") or {}
    if not isinstance(slot_overrides, dict):
        slot_overrides = {}
    override_main = str(preview_overrides.get("main_image") or "").strip()
    override_detail = _http_urls(preview_overrides.get("detail_images"))

    optimized_title = str(preview_overrides.get("title") or row.get("optimized_title") or "").strip()
    description = str(preview_overrides.get("description") or row.get("description") or "").strip()
    skc = str(row.get("skc") or "").strip()
    sku = str(core_fields.get("sku") or row.get("sku") or skc).strip()
    main_image_url = str(row.get("image_url") or "").strip()
    source_url = str(row.get("source_url") or "").strip()
    source_image_urls = row.get("source_image_urls") or []
    source_detail_image_urls = row.get("source_detail_image_urls") or []
    source_attributes = row.get("source_attributes") or []
    cost = row.get("cost")
    # 变种属性值翻译表（来源中文值 → 目标语言显示名，由 service 的 AI 翻译步骤生成）
    value_translations = row.get("variant_value_translations") or {}
    if not isinstance(value_translations, dict):
        value_translations = {}

    # 变种属性：SKU 自己的 attributes 优先，其次取商品级前两条「名称+值」属性。
    # 两者都先过清洗/校验层，剔除 Temu 采集混入的页面元数据噪音（品牌/评分/运费/支付/描述等）。
    if variant is not None:
        display_name = str(variant.get("display_name") or "").strip()
        variant_values = []
        for name_text, value_text in clean_variant_attributes(variant.get("attributes")):
            # 规格轴名称本地映射 + 属性值翻译（操作员编辑的 display_name 优先）
            export_value = display_name if display_name else value_translations.get(value_text, value_text)
            variant_values.append((name_text, export_value))
        variant_sku = str(variant.get("sku_id") or "").strip() or sku
    else:
        variant_values = []
        variant_sku = sku

    if not variant_values:
        # 商品级属性兜底：清洗后仅取前两条「真实规格轴」（颜色/尺寸/款式/容量…）。
        # 页面模块字段（iconUrl/moduleId）与参数表字段（品牌/产地/品类）不是变种维度，
        # 不能拿来凑规格轴——否则会导出成「颜色: <一个 gif 链接>」这类脏规格。
        # 无可用规格轴时走下方 规格/Standard 默认值。
        for name_text, value_text in clean_variant_attributes(source_attributes):
            if not _is_known_spec_axis(name_text):
                continue
            variant_values.append((name_text, value_translations.get(value_text, value_text)))
            if len(variant_values) >= 2:
                break

    variant_name_1, variant_value_1, variant_name_2, variant_value_2 = "", "", "", ""
    if variant_values:
        variant_name_1, variant_value_1 = variant_values[0]
        if len(variant_values) > 1:
            variant_name_2, variant_value_2 = variant_values[1]
    if not variant_name_1:
        variant_name_1 = "规格"
    if not variant_value_1:
        # 店小秘 *变种属性值一 必填；无规格值数据时对齐原型 _default_variant_export_value()
        variant_value_1 = "Estándar" if str(row.get("target_language") or "").strip().casefold() == "es" else "Standard"

    # 四宫格落位（对齐交接文档 §11.3）：预览图/素材图=第1张分图；轮播图=4张分图。
    # 四宫格总览图是运输/诊断产物，不是可上架轮播图，绝不能混入导出。
    # 生成图为本地路径（未上传 COS）时店小秘无法访问，仅 http(s) 生成图才可用，否则回退来源 http 图片。
    # 预检覆盖优先：用户改过标题/图片后以覆盖值为准，未改则走原生成/回退逻辑。
    generated_carousel = row.get("carousel_image_paths") or []
    detail_image_paths = row.get("detail_image_paths") or []
    scope = set(row.get("processing_scope") or [])
    generated_images = _http_urls(list(generated_carousel))
    if slot_overrides:
        # 新版尺寸画布以旧版整组人工轮播为基线再覆盖单槽。
        carousel_urls = _http_urls(
            [slot.get("value") for slot in apply_slot_overrides(row, preview_overrides)]
        )
        main_image = override_main if _is_http_url(override_main) else next(iter(carousel_urls), "")
        material_images = main_image
    elif "carousel_images" in preview_overrides:
        # 显式空清单表示删除全部轮播，不能回退到旧图或来源图。
        carousel_urls = _http_urls(override_carousel)
        main_image = override_main if _is_http_url(override_main) else next(iter(carousel_urls), "")
        material_images = main_image
    elif generated_images:
        carousel_urls = generated_images
        main_image = generated_images[0]
        material_images = generated_images[0]
    else:
        if scope & {"four_grid", "detail_images"}:
            # 处理范围包含图片却拿不到可导出的生成图：绝不回退来源原图。
            # 否则失败/未处理链接会以「成功」形式进店小秘，且用户无法从表格分辨。
            raise ValueError(
                f"{str(row.get('optimized_title') or row.get('title') or '商品')}: "
                "没有可导出的 AI 处理图（生成图为空或未发布为公网地址），不能回退来源原图；"
                "请重新处理该链接或忽略它"
            )
        carousel_urls = _http_urls(source_image_urls)
        main_image = main_image_url if _is_http_url(main_image_url) else next(iter(carousel_urls), "")
        # 店小秘 *产品素材图 为单值列（最大导入1条，对齐原型 DXM_COLUMNS[19]=main_image_url）
        material_images = next(iter(_http_urls(source_detail_image_urls)), "")
        if not material_images:
            material_images = main_image

    export_title = str(row.get("optimized_title") or row.get("title") or "").strip()
    grid_status = str((row.get("provider_status_classes") or {}).get("four_grid") or "")
    if "four_grid" in scope:
        # 与预检 readiness 同口径：四格至少 4 张，允许用户追加原尺寸图等额外图
        # （第 5 张起）。此前要求「恰好 4 张」，导致预检显示可导出、finalize 却报
        # 「轮播图需 4 张，当前 7 张」并整批导出失败。
        if len(carousel_urls) < 4:
            raise ValueError(
                f"{export_title or '商品'}: 轮播图至少需 4 张，当前 {len(carousel_urls)} 张；"
                "请先在预检页补齐或重试图片分支"
            )
        if grid_status == "source_fallback" and not (slot_overrides or override_carousel):
            raise ValueError(
                f"{export_title or '商品'}: AI 生图未成功，当前轮播为来源图兜底；"
                "请重试图片分支后再导出"
            )
    if not main_image and (
        bool(scope & {"four_grid", "detail_images"})
        or bool(carousel_urls)
        or bool(override_main)
    ):
        raise ValueError(f"{export_title or '商品'}: 缺少主图，无法导出")
    carousel = "\n".join(carousel_urls)

    # SKU 规格图：店小秘「预览图」列对齐原型 _build_dxm_row（DXM_COLUMNS[8]）——
    # 取变种自己的规格图，缺失时回退商品主图。缺省策略为 "auto"：按可用性判断结论决定
    # （结论干净且未失效→用规格原图，否则→主图），保证未人工干预时不会把来源规格图
    # （可能带中文）直接导出。预检侧「全部使用主图替代」通过 variant_image_mode=="main"
    # 强制走商品主图。*轮播图/素材图仍保持商品级不变。
    # 操作员在预检侧逐个 SKU 换过图时，显式替换优先于以上所有策略。
    variant_image_mode = str(preview_overrides.get("variant_image_mode") or "auto").strip().lower()
    variant_image = str((variant or {}).get("image_url") or "").strip()
    override_image = _variant_image_override_url(row, variant)
    if override_image:
        preview_image = override_image
    elif variant is not None and keep_featured_auto_source(row, variant_image_mode):
        # 精选自动只认自己的规格图；缺图留空，不拿商品主图冒充规格图。
        preview_image = featured_sku_source_url(variant)
    elif variant_image_mode == "main":
        preview_image = main_image
    elif variant_image_mode == "ai":
        # ai：规格图全部用 AI 重绘成品替代（导出时已写入 variant_image_urls）；
        # 未生成 / 失败 / 被剔除时回退商品主图，绝不直接导出规格原图。
        preview_image = main_image
    elif variant_image_mode == "auto" and not _variant_source_image_usable(row):
        # 判定不可用 / 未判定 → 回退主图；判定干净 → 沿用下方规格原图分支。
        preview_image = main_image
    elif not _is_http_url(variant_image):
        preview_image = main_image
    else:
        preview_image = variant_image

    # 详情图以 HTML 追加到产品描述（交接文档 §10/§12）；仅追加可外部访问的 http(s) 地址
    # Presence is semantic: an explicit empty array means the operator removed
    # every detail image and must never resurrect generated legacy values.
    detail_sources = (
        override_detail
        if "detail_images" in preview_overrides
        else _http_urls(detail_image_paths)
    )
    if "detail_images" in scope and not _http_urls(detail_sources):
        raise ValueError(
            f"{export_title or '商品'}: 详情图未生成或没有可访问地址；"
            "请先在预检页补齐或重试详情图"
        )
    detail_html = "".join(f'<img src="{value}" />' for value in detail_sources)
    if detail_html:
        description = f"{description}\n{detail_html}".strip()

    # 物流尺寸/重量与包装（对齐原型 _build_dxm_row：AI 尺寸预估 + 包装形状/类型导出标签）
    dimensions = row.get("product_dimensions") or {}
    if not isinstance(dimensions, dict):
        dimensions = {}
    package_fields, _ = _variant_shipping_package_fields(row, variant, preview_overrides)
    length = _export_dimension(
        package_fields.get("length_cm")
        if "length_cm" in package_fields
        else core_fields.get("length_cm") if "length_cm" in core_fields else dimensions.get("length_cm")
    )
    width = _export_dimension(
        package_fields.get("width_cm")
        if "width_cm" in package_fields
        else core_fields.get("width_cm") if "width_cm" in core_fields else dimensions.get("width_cm")
    )
    height = _export_dimension(
        package_fields.get("height_cm")
        if "height_cm" in package_fields
        else core_fields.get("height_cm") if "height_cm" in core_fields else dimensions.get("height_cm")
    )
    weight = _export_number(
        package_fields.get("weight_g")
        if "weight_g" in package_fields
        else core_fields.get("weight_g") if "weight_g" in core_fields else dimensions.get("weight_g")
    )
    package_shape, package_type = _package_export_values(dimensions)

    # 收集尺寸文本仅用于长宽高缺失时的尺寸兜底。导出重量始终采用当前重量，
    # 不再按长×宽×高计算抛重，也不再用抛重抬高当前重量。
    source_attr_map = source_attributes if isinstance(source_attributes, dict) else {}
    dimensions_texts: list[Any] = []
    if length not in ("", None) and width not in ("", None) and height not in ("", None):
        dimensions_texts.append(f"{length}*{width}*{height}")
    # 变种属性全部值（不限于导出前两条规格轴）与商品级属性都可能携带尺寸文本
    if variant is not None:
        variant_attributes = variant.get("attributes") or {}
        if isinstance(variant_attributes, dict):
            for attr_value in variant_attributes.values():
                dimensions_texts.append(attr_value)
                # 1688 规格表：变种属性值原文（如【45*50cm】2.5丝，常规款）是规格表 key，
                # 对应 value（如 "25 20 0.50 250 4"）携带完整 长/宽/高/体积/重量。
                spec_row = source_attr_map.get(attr_value)
                if spec_row:
                    dimensions_texts.append(spec_row)
    if isinstance(source_attributes, dict):
        dimensions_texts.extend(source_attributes.values())
    dimensions_texts.extend(value for _, value in variant_values)
    # 长宽高列兜底：AI 未产出 product_dimensions（长宽高缺失）时，从变种/规格表文本
    # 解析首个三维尺寸填列，保证店小秘 *长/宽/高（cm） 必填列非空。
    if length == "" or width == "" or height == "":
        for text in dimensions_texts:
            parsed_lwh = _parse_dimensions(text)
            if parsed_lwh is not None:
                length = _export_dimension(parsed_lwh[0])
                width = _export_dimension(parsed_lwh[1])
                height = _export_dimension(parsed_lwh[2])
                break

    # 建议售价（对齐原型 _build_dxm_row）：变种建议售价 → 行建议售价 → 来源成本；预检核心字段覆盖优先
    suggested_price = variant.get("suggested_price") if variant else None
    if suggested_price in (None, ""):
        suggested_price = row.get("suggested_price")
    if suggested_price in (None, ""):
        suggested_price = cost
    if core_fields.get("suggested_price") not in (None, ""):
        suggested_price = core_fields.get("suggested_price")

    # 申报价格（对齐原型 _declared_price_for）：
    # 显式申报价 → max(价, 150)；否则 建议售价×4，下限 150；无任何价据 → 150
    declared_price_value = variant.get("declared_price") if variant else None
    if declared_price_value in (None, ""):
        declared_price_value = row.get("declared_price")
    if core_fields.get("declared_price") not in (None, ""):
        declared_price_value = core_fields.get("declared_price")
    parsed_declared = _parse_money(declared_price_value)
    if parsed_declared is not None:
        declared_price_value = max(parsed_declared, DECLARED_PRICE_MIN_CNY)
    else:
        declared_price_value = _declared_price_fallback(suggested_price)
        if declared_price_value is None:
            declared_price_value = DECLARED_PRICE_MIN_CNY

    stock = _normalize_stock(variant.get("stock") if variant else None)
    if stock <= 0:
        stock = _normalize_stock(row.get("stock"))
    if core_fields.get("stock") not in (None, ""):
        stock = _normalize_stock(core_fields.get("stock"))

    # 店小秘重量导出统一以当前重量向上取整到 100：不足 100 按 100、
    # 不足 200 按 200……（最低 100）。
    # 店小秘要求材积重量（长×宽×高÷6）≤ 实际重量，否则报“材积重量大于实际重量，无法录入”。
    # 导出前兜底：若体积重量超过当前重量，以店小秘导入为准，将重量抬升到体积重量，避免导入失败。
    # 最后无论怎么算都不得超过 899g，超出封顶到 899，确保在店小秘导入范围内。
    weight = _dxm_enforce_volumetric_weight(length, width, height, _ceil_weight_for_export(weight))
    weight = _cap_dxm_weight(weight)
    # 封顶 899g 后体积重量仍可能大于重量（长×宽×高÷6 > 899 时重量侧已无解）：
    # 此时收缩长宽高让材积重量回到重量以内，并把长宽高重排为单调递减。
    length, width, height = _dxm_fit_dimensions(length, width, height, weight)

    # 列顺序必须与店小秘 POP Temu 模板（51 列）逐列对齐：
    # DXM_COLUMNS(26) + DXM_PRODUCT_MEDIA_COLUMNS(5) + DXM_SKU_CLASSIFICATION_COLUMNS(11) + DXM_SENSITIVE_COLUMNS(9)
    return [
        optimized_title,
        optimized_title,
        description,
        skc,
        variant_name_1,
        variant_value_1,
        variant_name_2,
        variant_value_2,
        preview_image,  # 预览图：SKU 规格图（缺失回退商品主图）
        declared_price_value if declared_price_value not in (None, "") else "",
        variant_sku,
        length,
        width,
        height,
        weight,
        "",  # 识别码类型
        "",  # 识别码
        source_url,
        carousel,
        material_images,
        package_shape,
        package_type,
        "",  # 外包装图片
        suggested_price if suggested_price not in (None, "") else "",
        stock,
        DEFAULT_SHIP_DAYS,  # 发货时效（天）
        "",  # 是否定制品
        "",  # 产品视频url
        "",  # 描述视频url
        "",  # 产品说明书
        "",  # 说明书语种
        "单品",  # SKU分类类型
        1,  # SKU分类数量
        "件",  # SKU分类单位
        "",  # 是否独立包装
        "",  # 单品净含量
        "",  # 单品净含量单位
        "",  # 内计共含件数
        "",  # 是否同品
        "",  # 总净含量
        "",  # 总净含量单位
        "",  # 包装清单
        "",  # 包装清单数量
        "",  # 是否敏感属性
        "",  # 敏感属性值
        "",  # 储电容量
        "",  # 刀具长度
        "",  # 刀刃角度
        "",  # 液体容量
        source_url,  # 来源URL（新模板列，店小秘仅记录）
        "",  # 产地
    ]


def _variant_shipping_package_fields(
    row: dict[str, Any],
    variant: dict[str, Any] | None,
    preview_overrides: dict[str, Any],
) -> tuple[dict[str, Any], set[str]]:
    """Return exportable package evidence for exactly one matched SKU.

    The 1688 package table can contain variants missing from the product's SKU
    matrix. Such rows are intentionally ignored here; showing them in precheck
    is useful, but allowing them to alter any exported SKU is not.
    """
    if not isinstance(variant, dict):
        return {}, set()
    variant_key = str(variant.get("sku_id") or "").strip()
    if not variant_key:
        return {}, set()
    package_record: dict[str, Any] | None = None
    records = row.get("shipping_package_records") or []
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict) or record.get("match_status") != "matched":
                continue
            if str(record.get("variant_key") or record.get("variant_sku_id") or record.get("record_key") or "").strip() == variant_key:
                package_record = record
                break
    if package_record is None:
        embedded = variant.get("shipping_package")
        if isinstance(embedded, dict) and embedded.get("match_status") == "matched":
            package_record = embedded
    if package_record is None:
        return {}, set()

    fields = {
        key: package_record[key]
        for key in ("length_cm", "width_cm", "height_cm", "weight_g")
        if _positive_export_number(package_record.get(key))
    }
    overrides = preview_overrides.get("shipping_package_records") or {}
    if not isinstance(overrides, dict):
        return fields, set()
    manual = overrides.get(variant_key)
    if not isinstance(manual, dict):
        return fields, set()
    manual_fields: set[str] = set()
    for key in ("length_cm", "width_cm", "height_cm", "weight_g"):
        if _positive_export_number(manual.get(key)):
            fields[key] = manual[key]
            manual_fields.add(key)
    return fields, manual_fields


def _positive_export_number(value: Any) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _package_export_values(dimensions: dict[str, Any]) -> tuple[str, str]:
    profile = str(dimensions.get("package_profile") or "").strip().lower()
    return _PACKAGE_EXPORT_BY_PROFILE.get(profile, _PACKAGE_EXPORT_DEFAULT)


def _export_number(value: Any) -> Any:
    """把数值型字段转成整数/float，空值保持空串（避免写入 0 掩盖缺失）。"""
    if value in (None, ""):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number == int(number):
        return int(number)
    return round(number, 2)


def _export_dimension(value: Any) -> Any:
    """把长宽高转成整数/两位小数，且**不四舍五入进位**（向下截断到两位小数）。

    尺寸一旦进位就会被放大：店小秘按导出的长×宽×高÷6 算材积重量，进位后的值可能超过
    我们校验时用的值，出现「本地校验通过、导入却报材积重量大于实际重量」。因此尺寸只
    截断不舍入，宁小不大。空值/非法值保持空串（避免写入 0 掩盖缺失）。
    """
    if value in (None, ""):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(number):
        return ""
    # 加 1e-9 抵消二进制浮点表示误差（如 4.23*100 得 422.99999999999994），
    # 但不足以把 4.235 抬到 4.24，保证仍是「截断」而不是「进位」。
    truncated = math.floor(number * 100 + 1e-9) / 100
    if truncated == int(truncated):
        return int(truncated)
    return truncated


def _ceil_weight_for_export(value: Any) -> Any:
    """店小秘重量导出向上取整到 100：不足 100 按 100、不足 200 按 200…（最低 100）。

    仅在有效数值上生效；空值/非数值原样返回，避免掩盖缺失。非正值（含 AI
    估出的 0）视为无效重量，导出为空而非写入 0。
    """
    if value in (None, ""):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if number <= 0:
        return ""
    ceiled = int(math.ceil(number / 100.0)) * 100
    return ceiled


# 店小秘重量导入上限：最终导出的重量（g）无论如何计算都不允许超过该值，
# 否则无法导入。超过时直接封顶到上限。
DXM_WEIGHT_MAX_GRAM = 899


def _cap_dxm_weight(value: Any, max_value: float = DXM_WEIGHT_MAX_GRAM) -> Any:
    """店小秘重量上限封顶：超过上限的导出重量封顶到 max_value，空值/非数值原样返回。"""
    if value in ("", None):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if number <= 0:
        return value
    return min(number, max_value)


def _dxm_enforce_volumetric_weight(length: Any, width: Any, height: Any, weight: Any) -> Any:
    """店小秘导入前保证 材积重量（长×宽×高÷6，单位 g）≤ 实际重量。

    店小秘校验：材积重量 > 实际重量 时报“材积重量大于实际重量，无法录入”。
    导出前兜底：仅当长/宽/高齐全且当前重量有效（正数）时，若体积重量超过当前重量，
    以店小秘导入为准，将重量抬升到体积重量并按 100 向上取整，避免导入失败。
    当前重量缺失/非正（导出为空）时不虚构重量，原样返回以保留缺失提示。
    """
    if length in ("", None) or width in ("", None) or height in ("", None):
        return weight
    try:
        volumetric = float(length) * float(width) * float(height) / 6.0
    except (TypeError, ValueError):
        return weight
    if weight in ("", None):
        return weight
    try:
        current = float(weight)
    except (TypeError, ValueError):
        return weight
    if current <= 0:
        return weight
    if current < volumetric:
        return _ceil_weight_for_export(volumetric)
    return weight


# 尺寸收缩下限：长宽高都不允许小于 1（一轴收缩到 1.1cm 仍不满足则继续收缩下一轴）。
DXM_MIN_DIMENSION_CM = 1.1


def _dxm_fit_dimensions(
    length: Any, width: Any, height: Any, weight: Any
) -> tuple[Any, Any, Any]:
    """收口导出长宽高：单调递减输出，且材积重量（长×宽×高÷6）不超过导出重量。

    店小秘重量最高只收 899g，因此体积重量 > 899g 时在重量侧已无解。此时按「高 → 宽 → 长」
    的顺序收缩尺寸：每轴取「刚好让材积重量不超过重量」的值（两位小数向下取整），
    收缩到下限 1.1cm 仍不够再收缩下一轴，保证导出行一定能过店小秘材积重量校验。
    材积重量与长宽高顺序无关，因此先按 长 ≥ 宽 ≥ 高 重排再收缩，导出顺序天然单调递减。
    尺寸一律向下截断（不四舍五入进位），避免进位放大导出值。尺寸缺失/非法时原样返回，
    避免虚构数据。
    """
    try:
        values = [float(length), float(width), float(height)]
    except (TypeError, ValueError):
        return length, width, height
    if not all(math.isfinite(value) and value > 0 for value in values):
        return length, width, height
    dimensions = sorted((_export_dimension(value) for value in values), reverse=True)
    limit = _dxm_volumetric_limit(weight)
    if limit is not None and dimensions[0] * dimensions[1] * dimensions[2] / 6.0 > limit:
        for index in (2, 1, 0):  # 高 -> 宽 -> 长
            others = dimensions[(index + 1) % 3] * dimensions[(index + 2) % 3]
            needed = math.floor(limit * 6.0 / others * 100 - 1e-6) / 100
            if needed >= DXM_MIN_DIMENSION_CM:
                dimensions[index] = needed
                break
            dimensions[index] = DXM_MIN_DIMENSION_CM
        # 收缩只降不升，但某轴原本就小于下限时会被抬到 1.1，重排一次保证输出仍单调递减。
        dimensions.sort(reverse=True)
    return tuple(_export_number(value) for value in dimensions)


def _dxm_volumetric_limit(weight: Any) -> float | None:
    """导出重量允许的最大材积重量（g）；重量缺失/非法时返回 None（不收缩）。"""
    try:
        limit = float(weight)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(limit) or limit <= 0:
        return None
    return min(limit, float(DXM_WEIGHT_MAX_GRAM))


# 尺寸文本模式：如 "30*20*10" / "30×20×10cm" / "40.5*30*20 CM"（1688 变种尺寸属性值）
_DIMENSIONS_PATTERN = re.compile(
    r"(?P<l>\d+(?:\.\d+)?)\s*[*×xX]\s*(?P<w>\d+(?:\.\d+)?)\s*[*×xX]\s*(?P<h>\d+(?:\.\d+)?)"
    r"\s*(?P<unit>cm|厘米|mm|毫米)?",
    re.IGNORECASE,
)

# 1688 规格表行格式：长 宽 高 体积 重量（如 "25 20 0.50 250 4"，取前三个数为长宽高，单位 cm）
_SPACED_DIMENSIONS_PATTERN = re.compile(
    r"(?P<l>\d+(?:\.\d+)?)\s+(?P<w>\d+(?:\.\d+)?)\s+(?P<h>\d+(?:\.\d+)?)"
)


def _parse_dimensions(value: Any) -> tuple[float, float, float] | None:
    """从文本提取 (长, 宽, 高) 厘米；无法识别返回 None。

    支持两种格式：
    1. 乘号分隔三维尺寸（30*20*10cm / 30×20×10 CM），单位 mm/毫米 时换算为厘米（÷10）。
    2. 空格分隔的 1688 规格表行（"25 20 0.50 250 4"，前三个数为长/宽/高 cm）。
    1688 变种尺寸属性常以毫米标注（如 34.5cm 商品写 "345*255*55mm"），
    因此必须换算后再写入长宽高列。
    """
    if value in (None, ""):
        return None
    match = _DIMENSIONS_PATTERN.search(str(value))
    if match:
        length = float(match.group("l"))
        width = float(match.group("w"))
        height = float(match.group("h"))
        unit = (match.group("unit") or "").lower()
        if unit in {"mm", "毫米"}:
            length, width, height = length / 10.0, width / 10.0, height / 10.0
    else:
        match = _SPACED_DIMENSIONS_PATTERN.search(str(value))
        if not match:
            return None
        length = float(match.group("l"))
        width = float(match.group("w"))
        height = float(match.group("h"))
    if length <= 0 or width <= 0 or height <= 0:
        return None
    return length, width, height


def _normalize_stock(value: Any) -> int:
    amount = _parse_money(value)
    if amount is None:
        return DXM_STOCK_MIN
    return max(DXM_STOCK_MIN, min(DXM_STOCK_MAX, int(amount)))


def _declared_price_fallback(cost: Any) -> float | None:
    """对齐原型 _declared_price_for：无显式申报价时 按成本(CNY)×4，下限 150。"""
    amount = _parse_money(cost)
    if amount is None or amount <= 0:
        return None
    return round(max(amount * DECLARED_PRICE_MULTIPLIER, DECLARED_PRICE_MIN_CNY), 2)


def _parse_money(value: Any) -> float | None:
    """对齐原型 _parse_money：从任意文本中提取第一个非负数字（容忍 $、￥、逗号等）。"""
    text = str(value or "").replace(",", "").strip()
    match = re.search(r"([0-9]+(?:\.[0-9]{1,4})?)", text)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _column_letter(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def create_error_report(rows: list[dict[str, Any]], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["item_id", "draft_id", "title", "status", "reason"])
        for row in rows:
            writer.writerow(
                [row.get("item_id"), row.get("product_draft_id"), row.get("title"), row.get("status"), row.get("reason")]
            )


def create_video_manifest(rows: list[dict[str, Any]], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["skc", "title", "source_url", "video_status"])
        for row in rows:
            writer.writerow([row.get("skc"), row.get("optimized_title"), row.get("source_url"), "pending"])


def _read_csv(content: bytes) -> list[dict[str, Any]]:
    decoded = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(StringIO(decoded))
    return [_normalize_row(dict(row), index) for index, row in enumerate(reader, start=2) if any(row.values())]


def _normalize_row(raw: dict[str, Any], row_number: int) -> dict[str, Any]:
    normalized: dict[str, Any] = {"raw_row": raw, "source_row": row_number}
    for target, aliases in HEADER_ALIASES.items():
        normalized[target] = next(
            (raw[alias] for alias in aliases if alias in raw and raw[alias] not in (None, "")), ""
        )
    title = str(normalized["title"] or "").strip()
    if not title:
        normalized["import_warning"] = "missing_title"
    normalized["title"] = title
    normalized["product_name"] = title
    normalized["source_ref"] = str(normalized.get("source_url") or f"workbook-row:{row_number}")
    # 店小秘模板的长/宽/高/重量列：归一为下游可确定性解析的物流原始文本。
    weight = str(normalized.get("weight_text") or "").strip()
    if weight:
        normalized["weight_text"] = weight
    length = str(normalized.get("length_cm") or "").strip()
    width = str(normalized.get("width_cm") or "").strip()
    height = str(normalized.get("height_cm") or "").strip()
    if length and width and height:
        normalized["package_info_text"] = f"{length}x{width}x{height}cm"
    return normalized


def _clean_header(value: Any) -> str:
    return str(value or "").replace("\n", " ").strip()


# ===== 妙手 Temu 导入模板（服饰类 / 非服饰类）=====
# 生成方式：以官方模板为底稿（保留第 1、2 行表头/字段说明），清掉示例数据行后
# 从第 3 行开始逐 SKU 写入。
#
# 模板缓存、列映射与逐行取值已抽到 wh_local/shared/miaoshou_workbook.py，与 POD 定制
# 共用同一份口径；这里只保留「商品结果 -> 店小秘行 -> 妙手行」的产品处理侧适配。


def create_miaoshou_workbook(
    rows: list[dict[str, Any]],
    kind: str,
    destination: Path,
    *,
    template_dir: Path | None = None,
) -> int:
    """按妙手导入模板生成导出工作簿：保留模板 Sheet1 结构，逐 SKU 写入导出结果。

    返回实际写入的数据行数。模板第 1 行表头、第 2 行字段说明保留，第 3 行起的
    示例数据将被清空后重写。
    """
    if kind not in MS_TEMPLATE_FILES:
        raise ValueError(f"unsupported miaoshou template kind: {kind}")
    expanded: list[dict[int, Any]] = []
    for product_row in rows:
        expanded.extend(_miaoshou_row_values(product_row, kind))
    return write_miaoshou_workbook(expanded, kind, destination, template_dir=template_dir)


def _miaoshou_row_values(row: dict[str, Any], kind: str) -> list[dict[int, Any]]:
    """把一个商品的导出结果展开为若干妙手 SKU 行（每行=一个变种，无变种=单行）。

    规格名/值、申报价、建议售价、长宽高、图片等基础取值与店小秘导出行保持同口径
    （复用 _dxm_single_export_row）；妙手侧差异统一在共享模块处理：
      - 描述列：详情图按「每行一个图片 URL」追加（妙手描述列不支持 <img> 标签）
      - 重量列：导出真实重量，不做店小秘的 100 取整/899 封顶
      - 产地/定制品/是否敏感属性：系统无数据，按既定默认值填写
    """
    preview_overrides = row.get("preview_overrides") or {}
    if not isinstance(preview_overrides, dict):
        preview_overrides = {}
    core_fields = preview_overrides.get("core_fields") or {}
    if not isinstance(core_fields, dict):
        core_fields = {}

    # 主编号：同一 SPU 的所有 SKU 行共用（取商品级 SKC/货号，不用变种 SKU）。
    skc = str(row.get("skc") or "").strip()
    product_sku = str(core_fields.get("sku") or row.get("sku") or "").strip()
    main_no = skc or product_sku

    # 产品描述：纯文本 + 详情图 URL（每行一个）；详情图优先级与店小秘一致。
    description = str(preview_overrides.get("description") or row.get("description") or "").strip()
    if "detail_images" in preview_overrides:
        detail_sources = _http_urls(preview_overrides.get("detail_images"))
    else:
        detail_sources = _http_urls(row.get("detail_image_paths"))
    lines = [description] if description else []
    lines.extend(detail_sources)
    description_text = "\n".join(lines)

    target_language = str(row.get("target_language") or "")
    variant_records = [
        item for item in (row.get("source_variant_records") or []) if isinstance(item, dict)
    ]
    if not variant_records and row.get("source_variants_deleted_all"):
        raise ValueError("没有保留的 SKU，请先恢复规格或重新采集")
    targets: list[dict[str, Any] | None] = [None] if not variant_records else variant_records
    # 与店小秘同口径：预检侧整行剔除的 SKU 不产生妙手行。
    excluded = _excluded_variant_keys(row)
    exported: list[dict[int, Any]] = []
    seen: set[tuple[Any, Any, Any, Any]] = set()
    for variant in targets:
        if variant is not None and excluded and variant_export_key(variant) in excluded:
            continue
        dxm_row = _dxm_single_export_row(row, variant)
        # 与店小秘一致：按「规格名1/值1 + 规格名2/值2」组合去重，避免同规格多价行
        # 在妙手被判重复。
        variant_key = (dxm_row[4], dxm_row[5], dxm_row[6], dxm_row[7])
        if variant_key in seen:
            continue
        seen.add(variant_key)
        # SKU 规格图：店小秘 18/19 列为商品级轮播/素材图，8 列为 SKU 规格图。妙手把
        # SKU 规格图落到颜色图（服饰）/预览图（非服饰），缺失或「全部使用主图替代」时
        # 回退商品级素材图（19 列，商品级，避免沿用已被换成规格图的 8 列）。
        carousel_text = str(dxm_row[18] or "").strip()
        product_image = str(dxm_row[19] or "").strip()
        if not product_image and carousel_text:
            product_image = carousel_text.splitlines()[0]
        variant_image_mode = str(preview_overrides.get("variant_image_mode") or "auto").strip().lower()
        variant_image = str((variant or {}).get("image_url") or "").strip()
        featured_auto = variant is not None and keep_featured_auto_source(row, variant_image_mode)
        # 精选自动直接复用店小秘取值，不能再按妙手素材图兜底。
        override_image = _variant_image_override_url(row, variant)
        if featured_auto:
            sku_image = dxm_row[8]
        elif override_image:
            sku_image = override_image
        else:
            # auto：仅在可用性判断结论干净且未失效时保留规格原图，否则回退商品主图。
            if variant_image_mode in {"main", "ai"} or (
                variant_image_mode == "auto" and not _variant_source_image_usable(row)
            ):
                variant_image = ""
            sku_image = variant_image or product_image
        exported.append(
            miaoshou_row_values(
                dxm_row,
                kind,
                main_no=main_no,
                description=description_text,
                # 妙手要求库存为「大于等于 0 的整数」：库存为 0 或缺失时也必须写出整数 0，
                # 留空会被判为导入失败（“库存，对应值必须是大于等于0的整数”）。
                stock=_normalize_stock(dxm_row[24]),
                weight_g=_miaoshou_raw_weight(row, variant, preview_overrides, core_fields),
                target_language=target_language,
                sku_image=sku_image,
                product_image=product_image,
                allow_color_image_fallback=not featured_auto,
            )
        )
    # 有变种记录时不再回退单行：全部被剔除意味着该商品不出现任何行。
    return exported


def _miaoshou_raw_weight(
    row: dict[str, Any],
    variant: dict[str, Any] | None,
    preview_overrides: dict[str, Any],
    core_fields: dict[str, Any],
) -> Any:
    """妙手重量：真实重量（g），不做店小秘的向上取整 100 与 899 封顶。

    取值链与店小秘一致：匹配到的 SKU 包装件重尺 → 预检核心字段 → 商品级 AI 估算。
    """
    dimensions = row.get("product_dimensions") or {}
    if not isinstance(dimensions, dict):
        dimensions = {}
    package_fields, _ = _variant_shipping_package_fields(row, variant, preview_overrides)
    weight_value = package_fields.get("weight_g")
    if weight_value in (None, ""):
        weight_value = core_fields.get("weight_g")
    if weight_value in (None, ""):
        weight_value = dimensions.get("weight_g")
    return _export_number(weight_value)
