"""Client-side batch freeze/settle lifecycle for direct AI processing.

灰度直连模式下，任务开始时调用服务端 ``/batch/freeze`` 冻结 N×40 积分并领取
短期密钥，客户端直连第三方处理；任务结束时 ``/batch/settle`` 按子项状态结算。
侧车文件只记录 freeze_id 等元信息（不落任何 token / 密钥），供启动对账识别
未结算批次——结算必须携带当时会话 token，由调用方提供。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ...config import default_config
from ...customer.remote_client import CustomerAuthClient

# 与服务端 billing/summary 的 pricing.features 对齐（文本 5 + 主图 20 = 单条链接 25）。
# 服务端已下线旧的 title/description/product_dimensions/four_grid/detail_images
# 子项 key，继续上报会被 /batch/settle 以 400 拒绝并让冻结一直挂在「处理中」。
TEXT_SUBITEM_FEATURE = "product_processing.text"
IMAGE_SUBITEM_FEATURE = "product_processing.image_grid_2k"
SUBITEM_FEATURES = (TEXT_SUBITEM_FEATURE, IMAGE_SUBITEM_FEATURE)
TEXT_SUBITEM_FEATURES = frozenset({TEXT_SUBITEM_FEATURE})
IMAGE_SUBITEM_FEATURES = frozenset({IMAGE_SUBITEM_FEATURE})

# 精选处理专属计费项：一次精选 = 一个商品一轮（含全部版式图与文案产出）固定 40 积分
# 一口价，不随版式张数变化。服务端 billing_pricing_items 需配置同名定价项为 40 分
# （待服务端确认），冻结与结算都按该 key 上报；单价常量仅用于提交前的预估提示，
# 实际扣费以冻结响应的 link_prices 为准。
MARKETING_BILLING_FEATURE = "marketing_images"
MARKETING_LINK_POINTS = 40
# 精选结算策略（2026-12-22 用户确认）：只看最终失败版式数量，不看用户选了多少个版式。
# 每失败 1 个版式退 25%（40 分 → 10 分），失败 2 个退 50%，以此类推，上限 100%。
# 例：只选 2 个且 2 个都失败 → 仍只退 50%（不是 100%）。
MARKETING_FAILED_LAYOUT_REFUND_PERCENT = 25


def _marketing_refund_percent(
    item_result: dict[str, Any], status_value: str
) -> int:
    """按最终缺失版式数量计算退款比例（0/25/50/75/100）。"""
    integrity = item_result.get("media_integrity")
    marketing = integrity.get("marketing") if isinstance(integrity, Mapping) else None
    requested: list[str] = []
    completed: list[str] = []
    if isinstance(marketing, Mapping):
        requested = [
            str(value).strip()
            for value in (marketing.get("requested") or [])
            if str(value or "").strip()
        ]
        completed = [
            str(value).strip()
            for value in (marketing.get("completed") or [])
            if str(value or "").strip()
        ]
    if not requested:
        # 没有营销版式进度记录：老口径 completed 按成功全价，失败/中断按全退。
        return 0 if status_value == "completed" else 100
    completed_set = set(completed)
    failed = [key for key in dict.fromkeys(requested) if key not in completed_set]
    return min(100, len(failed) * MARKETING_FAILED_LAYOUT_REFUND_PERCENT)

# 侧车文件是「读整文件 → 改 → 整文件写」，任务线程与对账线程并发时
# 读改写会互相覆盖（结算失败标记丢失 / 已结算记录复活为 open）。这里串行化。
_FREEZE_STORE_LOCK = threading.RLock()


def billing_client() -> CustomerAuthClient:
    return CustomerAuthClient(default_config().customer_auth_base_url, timeout_seconds=20)


def _open_freezes_path() -> Path:
    return Path(default_config().data_dir) / "product_processing" / "batch_freezes.json"


def _load_open_freezes(*, strict: bool = False) -> dict[str, Any]:
    """读侧车；文件不存在视为空。

    ``strict=True`` 供「读-改-写」路径使用：读失败必须抛出，**绝不能**当成空表后
    把新内容整体写回 —— 那会把其它 freeze 记录一并抹掉，积分只能等 TTL 释放。
    只读查询仍用宽松模式返回 {}，不因单个文件问题打断展示。
    """
    path = _open_freezes_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _save_open_freezes(data: dict[str, Any]) -> None:
    path = _open_freezes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 唯一临时名 + 原子替换：原来所有写者共用 `.tmp`，并发时第二个 replace
    # 会抛 FileNotFoundError。
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def remember_freeze(
    freeze_id: str,
    *,
    account_id: str,
    workspace_id: str,
    task_id: int,
    link_count: int,
    scope: list[str],
    item_ids: list[int] | None = None,
    retry_mode: str = "",
) -> None:
    """Record an open batch freeze (metadata only, never tokens or keys).

    ``item_ids`` 记录冻结时刻的 pending 商品条目；结算时按它过滤上报明细，
    保证与冻结的 link_count 严格一致（重试/混合状态任务不会多报）。
    """
    with _FREEZE_STORE_LOCK:
        data = _load_open_freezes(strict=True)
        data[freeze_id] = {
            "account_id": account_id,
            "workspace_id": workspace_id,
            "task_id": int(task_id),
            "link_count": int(link_count),
            "scope": [str(item) for item in (scope or [])],
            "item_ids": [int(item_id) for item_id in (item_ids or [])],
            "retry_mode": retry_mode,
            "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "settled": False,
        }
        _save_open_freezes(data)


def snapshot_settlement(freeze_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with _FREEZE_STORE_LOCK:
        data = _load_open_freezes(strict=True)
        record = data.get(str(freeze_id))
        if record is None:
            raise LookupError("batch freeze record not found")
        saved = record.get("settlement_payload")
        if not isinstance(saved, dict):
            # 首次落盘即固定本轮结果；网络重试和后续任务重跑只能重放该快照。
            record["settlement_payload"] = payload
            _save_open_freezes(data)
            saved = payload
        return json.loads(json.dumps(saved))


def forget_freeze(freeze_id: str) -> None:
    with _FREEZE_STORE_LOCK:
        data = _load_open_freezes(strict=True)
        if freeze_id in data:
            data[freeze_id]["settled"] = True
            _save_open_freezes(data)


def abandon_freeze(freeze_id: str, reason: str) -> None:
    """作废一个已不可能再结算的冻结记录（服务端 4xx 终态拒绝）。

    批次超过服务端 TTL 被释放后，``/batch/settle`` 会永远返回 409
    （"batch freeze is no longer active"）；若只打失败标记而保留 open，
    每次对账都会再打一轮必然失败的请求，形成永久重试。这里置
    ``settled=True`` 停止重试，同时写入 void 痕迹供排查（记录不删除）。
    """
    with _FREEZE_STORE_LOCK:
        try:
            data = _load_open_freezes(strict=True)
        except (OSError, ValueError):
            # 与 mark_freeze_settle_failure 相同：读不到就不能写，
            # 否则会把其它 freeze 记录整体抹掉。
            return
        record = data.get(str(freeze_id))
        if record is None:
            return
        record["settled"] = True
        record["settle_status"] = "void"
        record["settle_error"] = str(reason or "")[:300]
        record["settle_abandoned_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data[str(freeze_id)] = record
        _save_open_freezes(data)


def mark_freeze_settle_failure(freeze_id: str, error: str) -> None:
    """Record a failed settlement attempt on the open-freeze sidecar.

    The record stays open (``settled=False``) so later reconciliation or the
    server TTL can still settle/release it; the failure fields feed diagnostics
    and avoid silently hiding why points remain locked.
    """
    with _FREEZE_STORE_LOCK:
        try:
            data = _load_open_freezes(strict=True)
        except (OSError, ValueError):
            # 读不到就不能写：写入会把其它 freeze 记录整体抹掉。
            # 这里只放弃打标，不能让「记录失败」这个动作反过来掩盖原始异常。
            return
        record = data.get(str(freeze_id))
        if record is None:
            return
        previous_attempts = int(record.get("settle_attempts") or 0)
        record["settle_attempts"] = previous_attempts + 1
        record["settle_status"] = "failed"
        record["settle_error"] = str(error or "")[:300]
        record["settle_last_error_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data[str(freeze_id)] = record
        _save_open_freezes(data)


def open_freezes_for_account(account_id: str, *, strict: bool = False) -> list[dict[str, Any]]:
    return [
        {**record, "freeze_id": freeze_id}
        for freeze_id, record in _load_open_freezes(strict=strict).items()
        if str(record.get("account_id") or "") == str(account_id) and not record.get("settled")
    ]


def open_freeze_record(freeze_id: str) -> dict[str, Any] | None:
    """Return one still-open freeze record (or None when settled/unknown)."""
    record = _load_open_freezes().get(str(freeze_id))
    if record is None or record.get("settled"):
        return None
    return {**record, "freeze_id": str(freeze_id)}


def billing_freeze_scope(settings: dict[str, Any]) -> list[str]:
    """冻结上报的计费 scope 口径。

    精选处理一口价：只报专属计费项 ``marketing_images``（40/商品）；
    其余商品处理按实际启用的新计费项上报（文本 / 主图），
    旧 scope 名服务端已不识别，会导致冻结金额为 0 且结算被拒。
    """
    return _enabled_features(settings)


def _enabled_features(settings: dict[str, Any]) -> list[str]:
    # 精选处理一口价：只报专属计费项（40/商品），不再按文字/图片子项拆分计费；
    # 跳过文案、图集回退来源图等子项级退款语义对一口价不适用。
    if settings.get("marketing_images"):
        return [MARKETING_BILLING_FEATURE]
    scope = set(settings.get("processing_scope") or [])
    text_enabled = bool(
        {"title", "details", "product_dimensions"} & scope
        or settings.get("title_optimize", True)
        or settings.get("description", True)
        or settings.get("size", True)
    )
    image_enabled = bool(
        "four_grid" in scope
        or "detail_images" in scope
        or settings.get("grid_image", True)
        or settings.get("image_rewrite", True)
        or settings.get("detail_image", True)
    )
    enabled: list[str] = []
    if text_enabled:
        enabled.append(TEXT_SUBITEM_FEATURE)
    if image_enabled:
        enabled.append(IMAGE_SUBITEM_FEATURE)
    return [feature for feature in SUBITEM_FEATURES if feature in enabled]


def derive_item_results(
    task_items: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    paid_retry: bool = False,
    retry_premium: bool = True,
    cancelled: bool = False,
) -> list[dict[str, Any]]:
    """按任务结果把每条链接折算成子项状态上报。

    状态契约（与 auth-api compute_batch_charge 一致）：
    - success    成功，扣全价
    - intercept  有返回但质量门拦截/用户取消任务，退半价（即按冻结积分 50% 扣除）
    - no_return  上游无返回/整条失败，全退
    一期保守策略：completed 链接全部 success；失败链接全部 no_return
    （拦截退半的细分留到 ai_notes 里带 quality-gate 标记时再细化）。
    精选处理（marketing_images 一口价）：按最终失败版式数量退 25%/个（上限 100%），
    通过条目上的 ``refund_percent`` 告知服务端，不看用户总共选了几个版式。
    例外：生图失败回退来源图（four_grid=source_fallback）的 completed 链接，其
    图像子项（four_grid/detail_images）按 no_return 全额退款，文字子项照常计费。

    ``cancelled=True``：任务被用户取消（含页面关闭触发取消），已完成链接照常
    success 全价扣，未完成链接按 ``intercept`` 退半（对应服务端 50% 结算）。
    ``paid_retry=True``：手动付费重试，无论成功失败都按全价扣（服务器按 paid_retry
    结算，不再按子项退款）。``retry_premium=False``：系统自动重试轮，不加重试溢价
    （两轮系统重试不向用户计费）。
    """
    features = _enabled_features(settings)
    is_marketing = features == [MARKETING_BILLING_FEATURE]
    results: list[dict[str, Any]] = []
    for index, item in enumerate(task_items, start=1):
        status_value = str(item.get("status") or "")
        item_result = item.get("result") if isinstance(item.get("result"), dict) else {}
        # 精选处理：按最终失败版式数量退款，不看用户选了几个版式；取消/付费重试沿用各自口径。
        if is_marketing and not paid_retry and not (cancelled and status_value != "completed"):
            refund_percent = _marketing_refund_percent(item_result, status_value)
            if refund_percent >= 100:
                sub_status = "no_return"
            elif refund_percent > 0:
                sub_status = "intercept"
            else:
                sub_status = "success"
            entry: dict[str, Any] = {
                "link_idx": index,
                "subitems": [{"feature": MARKETING_BILLING_FEATURE, "status": sub_status}],
                "refund_percent": refund_percent,
            }
            if retry_premium and bool(item.get("billing_retried")):
                entry["subitems"][0]["retried"] = True
            results.append(entry)
            continue
        skipped_kinds = {
            str(value or "").strip()
            for value in (item_result.get("billing_skipped_kinds") or [])
            if str(value or "").strip()
        }
        # 图片生图失败回退来源图：识别“未选主图（导出回退来源图）”类链接。
        # 这类链接 AI 并未真正产出可用处理后图，应把图像子项全额退款（no_return），
        # 而不是按 success 全价扣费；文案/详情等成功子项照常计费。
        image_source_fallback = bool(
            str((item_result.get("provider_status_classes") or {}).get("four_grid") or "") == "source_fallback"
        )
        image_no_return_features: set[str] = set()
        if image_source_fallback:
            image_no_return_features = IMAGE_SUBITEM_FEATURES & set(features)
        if status_value == "completed":
            subitems = [
                {
                    "feature": feature,
                    "status": (
                        "no_return"
                        if (
                            ("text" in skipped_kinds and feature in TEXT_SUBITEM_FEATURES)
                            or feature in image_no_return_features
                        )
                        else "success"
                    ),
                }
                for feature in features
            ]
        elif cancelled:
            # 用户取消：未完成链接按 50%（intercept）结算，而非全退。
            subitems = [{"feature": feature, "status": "intercept"} for feature in features]
        else:
            subitems = [{"feature": feature, "status": "no_return"} for feature in features]
        # 手动付费重试：无论成败都按全价计费（服务器依据 paid_retry 强制全价）。
        if paid_retry:
            subitems = [{"feature": feature, "status": "success"} for feature in features]
        # 重试溢价：链接发生过 AI 重试/重绘/修复时给每个子项打 retried 标记，
        # 服务端按重试单价结算（老服务端忽略该字段，保持固定价兼容）。
        # 系统自动重试轮关闭该溢价，确保两轮自动重试不消耗积分。
        if retry_premium and bool(item.get("billing_retried")):
            for subitem in subitems:
                subitem["retried"] = True
        entry: dict[str, Any] = {"link_idx": index, "subitems": subitems}
        if paid_retry:
            entry["paid_retry"] = True
        results.append(entry)
    return results


def settle_batch(
    client: CustomerAuthClient,
    token: str,
    freeze_id: str,
    task_items: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    paid_retry: bool = False,
    retry_premium: bool = True,
    cancelled: bool = False,
) -> dict[str, Any]:
    """结算一个冻结批次（幂等：重复结算由服务端返回已结算结果）。"""
    payload = {
        "items": derive_item_results(
            task_items,
            settings,
            paid_retry=paid_retry,
            retry_premium=retry_premium,
            cancelled=cancelled,
        ),
    }
    return client.settle_batch_points(token, freeze_id, payload)
