"""草稿池「SKU 规格图可用性判断」结论的存放结构、指纹与有效性校验。

判断在草稿池由用户手动触发，结论落库到 ``product_processing_drafts.sku_availability_json``。
结论的有效期不靠时间戳，而靠 ``fingerprint``：把参与检测图片的 ``content_hash``
按稳定顺序拼起来再 hash。这样：

- 图片重新物化但字节相同 → 指纹不变 → 结论仍然有效（省一次重检）；
- 图片被替换 / 增删 → 指纹变化 → 结论自动失效，回退到「未判定」。

导出侧的 ``auto`` 策略只认「明确判定过、判定干净且指纹有效」这一种情况为可用；
其余（不可用 / 未判定 / 超阈值跳过 / 口径放宽 / 指纹失效）一律维持保守行为，
确保自动化只可能让结果变好，不会变差。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from .policy import is_safe_external_url

# 结论状态取值。
STATUS_CLEAN = "clean"
STATUS_UNAVAILABLE = "unavailable"
STATUS_SKIPPED = "skipped"
STATUS_MISSING = "missing"
STATUS_PENDING = "pending"
# 规格图已注册但还没物化完（预检页显示「等待同步」）。这不是结论：此刻检不出规格图只是
# 暂时现象，据部分图得出的结论也会在剩余图就绪后因指纹变化失效。落成暂缓状态后由
# 素材物化收尾自动补判，避免把链接提前判死、导出直接用商品主图替代规格原图。
STATUS_PENDING_SYNC = "pending_sync"

# 只有这两种状态是「明确判定过」，其余一律视为未判定。
DECIDED_STATUSES = frozenset({STATUS_CLEAN, STATUS_UNAVAILABLE})

# 店小秘要求「变种预览图必须为 1:1 尺寸」，而该列正是我们导出的 SKU 规格原图列。
# 判定宽高是否 1:1 的容差：允许 1% 的相对误差（最小 1px），避免把 1024x1023 这类
# 仅差一两像素的方图误判成非方图；来源图本质上不会有这种舍入误差。
SQUARE_TOLERANCE_RATIO = 0.01

# 店小秘还要求变种预览图最小边不低于 800px，否则整单发布失败。来源规格原图常是
# 750x750 之类的旧尺寸，导出时会物理放大到该下限（见 preview_image_service 的
# 800×800 规范化）。这里只负责「是否需要规范化」的判定。
MIN_SKU_IMAGE_SIZE = 800


def _has_marketing_scope(scope: Any) -> bool:
    if isinstance(scope, str):
        scope = [value.strip() for value in scope.split(",")]
    return isinstance(scope, (list, tuple)) and "marketing_images" in scope


def is_featured_processing(
    result: Mapping[str, Any], settings: Mapping[str, Any] | None = None,
) -> bool:
    """识别精选任务；旧任务结果没有范围时也可用任务设置识别。"""
    settings = settings if isinstance(settings, Mapping) else {}
    return (
        result.get("featured_sku") is True
        or _has_marketing_scope(result.get("processing_scope"))
        or _has_marketing_scope(settings.get("processing_scope"))
        or settings.get("marketing_images") is True
    )


def keep_featured_auto_source(
    result: Mapping[str, Any], mode: str | None, settings: Mapping[str, Any] | None = None,
) -> bool:
    return (mode or "auto").strip().lower() in {"", "auto"} and is_featured_processing(result, settings)


def featured_sku_source_url(record: Mapping[str, Any]) -> str:
    """精选自动只接受该 SKU 自己的公开图片地址。"""
    for key in ("image_url", "imageUrl"):
        source = str(record.get(key) or "").strip()
        if source and is_safe_external_url(source):
            return source
    return ""


def is_square_view(view: Mapping[str, Any]) -> bool:
    """该规格图宽高是否为 1:1。

    宽高缺失（0 / 非法值）时返回 True：无从判断不误报，避免把「尺寸读不出来」的图
    整批打成非方图、连带把这些链接全部回退主图。
    """
    try:
        width = int(view.get("width") or 0)
        height = int(view.get("height") or 0)
    except (TypeError, ValueError):
        return True
    if width <= 0 or height <= 0:
        return True
    return abs(width - height) <= max(1, round(max(width, height) * SQUARE_TOLERANCE_RATIO))


def is_min_side_ok(view: Mapping[str, Any], *, minimum: int = MIN_SKU_IMAGE_SIZE) -> bool:
    """该规格图最小边是否 ≥ 店小秘下限（默认 800px）。

    宽高缺失（0 / 非法值）时返回 True：无从判断不误报，交由后续实际读取图片时兜底，
    避免把「尺寸元数据读不出来」的图误判成「太小」而错误回退主图。
    """
    try:
        width = int(view.get("width") or 0)
        height = int(view.get("height") or 0)
    except (TypeError, ValueError):
        return True
    if width <= 0 or height <= 0:
        return True
    return min(width, height) >= int(minimum)


def needs_normalize_view(view: Mapping[str, Any], *, minimum: int = MIN_SKU_IMAGE_SIZE) -> bool:
    """该规格原图导出前是否需要「物理规范化」到 800×800。

    命中任一条件即需要：非 1:1（店小秘强制方图），或最小边 < 800（店小秘最小尺寸）。
    宽高缺失时视为「无需规范化」——导出侧会直接沿用原始字节，不做无谓重编码。
    """
    try:
        width = int(view.get("width") or 0)
        height = int(view.get("height") or 0)
    except (TypeError, ValueError):
        return False
    if width <= 0 or height <= 0:
        return False
    if not is_square_view(view):
        return True
    return min(width, height) < int(minimum)


def fingerprint_of(sku_views: Sequence[Mapping[str, Any]]) -> str:
    """参与检测的规格图内容指纹（空图集返回空串）。

    取每张图的 ``content_hash``，按 (sku_id, slot_id, sort_order, asset_id) 稳定排序
    后拼接再 hash。拿不到内容哈希时退回 ``asset:<id>``，保证仍可比较——宁可保守失效，
    也不把「无从比较」误判为「有效」。
    """
    parts: list[str] = []
    for view in sorted(
        sku_views,
        key=lambda item: (
            str(item.get("sku_id") or ""),
            str(item.get("slot_id") or ""),
            int(item.get("sort_order") or 0),
            str(item.get("asset_id") or ""),
        ),
    ):
        content_hash = str(view.get("content_hash") or "").strip()
        if not content_hash:
            content_hash = f"asset:{view.get('asset_id') or ''}"
        parts.append(f"{view.get('sku_id') or ''}:{content_hash}")
    if not parts:
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def dump(payload: Mapping[str, Any] | None) -> str:
    """序列化结论；``None`` / 空字典表示清空（回到「从未判定」）。"""
    if not payload:
        return ""
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def load(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, Mapping) else {}


def text_boxes_map(stored: Mapping[str, Any] | None) -> dict[str, str]:
    """落库结论里各变种的中文框原文 ``x0,y0,x1,y1|...``（原图像素）。

    导出侧的避让裁剪必须拿到这份数据才能真正裁字；此前只在预览链路里直接读了落库
    原值，导出侧拿到的是 ``resolve_draft_usable`` 的解析结果，其中没有这一项，导致
    「预览显示已裁字、导出却是带中文的原图」。
    """
    if not stored:
        return {}
    boxes_map = stored.get("sku_text_boxes")
    if not isinstance(boxes_map, Mapping):
        return {}
    return {
        str(key).strip(): str(value or "").strip()
        for key, value in boxes_map.items()
        if str(key or "").strip() and str(value or "").strip()
    }


def resolve_draft_usable(
    stored: Mapping[str, Any] | None,
    *,
    current_fingerprint: str | None,
    fingerprint_error: bool = False,
) -> dict[str, Any]:
    """把落库结论 + 当前图集指纹解析成导出侧可直接消费的判定结果。

    ``fingerprint_error=True`` 表示当前图集读不出来（媒体不可用），保守按未判定处理。
    """
    judged, clean, reason = _resolve(stored, current_fingerprint=current_fingerprint, fingerprint_error=fingerprint_error)
    text_box_keys = text_box_variant_keys(stored) if judged else []
    return {
        "judged": judged,
        "clean": clean,
        # 「检出中文」但文字位置已知时，导出侧会先尝试避让裁剪：裁得下来就照常使用规格
        # 原图（比整条回退商品主图好得多），裁不下来仍回退主图，因此这里按可用放行。
        "usable_source": clean or bool(text_box_keys),
        "reason": reason,
        # 结论有效时一并给出「检出中文的 SKU」，供导出侧兜底剔除。
        "chinese_variant_keys": chinese_variant_keys(stored) if judged else [],
        # 结论有效时给出「规格原图不是 1:1」的 SKU，供预检页给出可照做的提示。
        "not_square_variant_keys": not_square_variant_keys(stored) if judged else [],
        # 结论有效时给出「中文位置已知、导出可尝试避让裁剪」的 SKU：裁剪能把「检出中文 =
        # 整条回退主图」救济成「保留规格原图」，是这里唯一可能让结果变好的余量。
        "text_box_variant_keys": text_box_keys,
        # 各变种的中文框原文：导出侧据此真正执行避让裁剪（没有它就只能整条回退主图）。
        "sku_text_boxes": text_boxes_map(stored) if judged else {},
        # 文字框已知但裁不出可用正方形的变种：导出与预检都改用商品主图。
        "uncropable_variant_keys": uncropable_variant_keys(stored) if judged else [],
        # 结论有效时给出「导出前需物理规范化到 800×800」的 SKU 变种导出键：非 1:1 或最小边
        # < 800 的规格原图，导出侧据此放大/补方，保证店小秘能发布。
        "needs_normalize_variant_keys": needs_normalize_variant_keys(stored) if judged else [],
    }


def resolve_chinese_variant_keys(
    stored: Mapping[str, Any] | None,
    *,
    current_fingerprint: str | None,
    fingerprint_error: bool = False,
) -> list[str]:
    """导出侧兜底剔除：判定有效且检出中文的 SKU 变种导出键。

    与 ``resolve_draft_usable`` 共用有效性口径（未判定 / 口径放宽 / 指纹失效一律不生效），
    避免拿过期结论误删导出行。
    """
    judged, _clean, _reason = _resolve(
        stored, current_fingerprint=current_fingerprint, fingerprint_error=fingerprint_error,
    )
    return chinese_variant_keys(stored) if judged else []


def chinese_variant_keys(stored: Mapping[str, Any] | None) -> list[str]:
    """落库结论里「检出中文」的变种导出键（去重排序）。

    ``all_sku_chinese`` 表示该链接所有有规格图的 SKU 都含中文：此时不做 SKU 级剔除
    （否则整条商品会从导出表格里消失），按现状回退商品主图，因此返回空。
    """
    if not stored or bool(stored.get("all_sku_chinese")):
        return []
    raw = stored.get("chinese_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({str(value).strip() for value in raw if str(value or "").strip()})


def not_square_variant_keys(stored: Mapping[str, Any] | None) -> list[str]:
    """落库结论里「规格原图不是 1:1」的变种导出键（去重排序）。"""
    if not stored:
        return []
    raw = stored.get("not_square_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({str(value).strip() for value in raw if str(value or "").strip()})


def needs_normalize_variant_keys(stored: Mapping[str, Any] | None) -> list[str]:
    """落库结论里「导出前需物理规范化到 800×800」的变种导出键（去重排序）。

    覆盖「非 1:1」与「最小边 < 800」两类规格原图，导出侧据实际字节再做一次精确判断
    （宽高元数据缺失时宁可保留原图也不误放大）。
    """
    if not stored:
        return []
    raw = stored.get("needs_normalize_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({str(value).strip() for value in raw if str(value or "").strip()})


def text_box_variant_keys(stored: Mapping[str, Any] | None) -> list[str]:
    """落库结论里「带中文文字框、导出时可尝试避让裁剪」的变种导出键（去重排序）。

    与 ``chinese_variant_keys`` 的区别：那个是「检出中文 → 剔除整个变种」，这里只是
    「文字位置已知 → 裁掉文字保留原图」。``all_sku_chinese`` 时原逻辑不剔除变种而是
    整条回退主图，但裁剪仍可能救回其中几张图，因此不在此处排除。
    """
    if not stored:
        return []
    raw = stored.get("text_box_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({str(value).strip() for value in raw if str(value or "").strip()})


def uncropable_variant_keys(stored: Mapping[str, Any] | None) -> list[str]:
    """落库结论里「中文框已知但裁不出可用正方形」的变种导出键（去重排序）。

    这类规格图多是尺寸/卖点信息图，中文几乎铺满，硬裁会把主体切掉；导出与预检统一
    改用商品主图，界面上也不会再标「已裁字」。
    """
    if not stored:
        return []
    raw = stored.get("uncropable_variant_keys") or []
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({str(value).strip() for value in raw if str(value or "").strip()})


def parse_boxes(raw: Any) -> list[tuple[int, int, int, int]]:
    """把 ``x0,y0,x1,y1|x0,y0,x1,y1`` 解析成框列表（非法片段直接丢弃）。"""
    boxes: list[tuple[int, int, int, int]] = []
    for chunk in str(raw or "").split("|"):
        parts = [part.strip() for part in chunk.split(",") if part.strip()]
        if len(parts) != 4:
            continue
        try:
            x0, y0, x1, y1 = (int(float(part)) for part in parts)
        except (TypeError, ValueError):
            continue
        if x1 > x0 and y1 > y0:
            boxes.append((x0, y0, x1, y1))
    return boxes


def text_boxes_for(
    stored: Mapping[str, Any] | None, variant_key: str,
) -> list[tuple[int, int, int, int]] | None:
    """取某个变种落库的中文框 ``x0,y0,x1,y1|...``（原图像素）。

    返回 ``None`` 表示「该变种从没被检测过」，调用方需要现场补一次 OCR；返回 ``[]``
    表示「检测过且没有残留可用框」，不必再跑推理。
    """
    if not stored:
        return None
    boxes_map = stored.get("sku_text_boxes")
    if not isinstance(boxes_map, Mapping) or variant_key not in boxes_map:
        return None
    return parse_boxes(boxes_map.get(variant_key))


def merge_excluded_variant_keys(
    overrides: dict[str, Any], keys: Sequence[str],
) -> dict[str, Any]:
    """把「检出中文的 SKU」并入 ``excluded_variant_keys``（与手工排除取并集）。

    就地改写并返回 ``overrides``；没有可并入的键时原样返回，避免把「未设置」写成显式空。
    """
    normalized = [str(key).strip() for key in keys if str(key or "").strip()]
    if not normalized:
        return overrides
    merged = [
        str(key).strip()
        for key in (overrides.get("excluded_variant_keys") or [])
        if str(key or "").strip()
    ]
    known = set(merged)
    for key in normalized:
        if key not in known:
            merged.append(key)
            known.add(key)
    overrides["excluded_variant_keys"] = merged
    return overrides


def _resolve(
    stored: Mapping[str, Any] | None,
    *,
    current_fingerprint: str | None,
    fingerprint_error: bool,
) -> tuple[bool, bool, str]:
    """结论有效性判定，返回 ``(是否明确判定且有效, 是否判定干净, reason)``。"""
    if not stored:
        return False, False, "never_judged"
    if bool(stored.get("scope_relaxed")):
        return False, False, "scope_relaxed"
    status = str(stored.get("status") or "")
    if status not in DECIDED_STATUSES:
        return False, False, "not_decided" if not status else status
    if fingerprint_error:
        return False, False, "media_unavailable"
    if not current_fingerprint or current_fingerprint != str(stored.get("fingerprint") or ""):
        return False, False, "fingerprint_stale"
    if status == STATUS_UNAVAILABLE:
        # 保留落库时的细化原因（not_square_image / chinese_detected / too_many_sku_images /
        # no_sku_image / text_check_failed），前端据此展示「非 1:1 需裁剪」等可执行提示；
        # 折叠成粗粒度 unavailable 会让这些提示与红标永不生效。
        detail = str(stored.get("reason") or "").strip()
        if detail:
            return True, False, detail
    return True, status == STATUS_CLEAN, status


def keep_active_sku_views(
    sku_views: Sequence[Mapping[str, Any]], raw: Mapping[str, Any] | None,
) -> tuple[list[Mapping[str, Any]], bool]:
    """只保留「当前仍保留在草稿里」的 SKU 对应的规格图绑定。

    草稿池删除 SKU 规格只改写 ``raw_payload.source_variant_records``，不会同步失效
    媒体绑定，直接用绑定计数会把已删除（甚至更早的历史残留）的规格图也算进去。这里按
    现存变种的 ``sku_id`` / ``spec_text`` 反查绑定；若现存变种完全没有可用标识，则退回
    不过滤，避免误伤正常草稿。

    返回 ``(过滤后的视图, 是否放宽口径)``。放宽口径意味着筛选形同虚设，结论不能保证
    覆盖导出实际使用的图集，调用方不应据此判定为「可用」。
    """
    records = (raw or {}).get("source_variant_records")
    if not isinstance(records, list):
        # 老批次没有该字段：无法按现存变种过滤，属放宽口径——不过滤但标记 relaxed，
        # 结论不能保证覆盖导出实际使用的图集，调用方不应据此判定为「可用」。
        return list(sku_views), True
    sku_ids: set[str] = set()
    labels: set[str] = set()
    for record in records:
        if not isinstance(record, Mapping):
            continue
        sku_id = str(record.get("sku_id") or record.get("source_sku_id") or "").strip()
        if sku_id:
            sku_ids.add(sku_id)
        label = str(record.get("spec_text") or "").strip()
        if not label:
            attributes = record.get("attributes")
            if isinstance(attributes, Mapping):
                label = " ".join(
                    str(value) for value in attributes.values()
                    if value is not None and str(value).strip()
                ).strip()
        if label:
            labels.add(label)
    if not sku_ids and not labels:
        return list(sku_views), True
    return [
        view for view in sku_views
        if str(view.get("sku_id") or "") in sku_ids
        or str(view.get("variant_label") or "") in labels
    ], False
