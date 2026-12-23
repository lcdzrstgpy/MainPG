"""业务数据同步：两台电脑之间导出 / 合并导入采集与经营数据。

与 :mod:`wh_local.migration` 的分工：
  - migration 是「换新电脑」的整库快照替换，导入后必须重启；
  - 本模块是「办公室 / 家里来回切」的采集品与业务数据增量合并，导入时逐行 upsert，
    保留目标机更新过的数据，不需要重启；采集品图片素材随包走，
    导入时还原到新机器的素材根目录并改写库内绝对路径。

包格式（``.mainpgsync``，本质是 zip）::

    manifest.json
    data/<table>.jsonl
    assets/<相对素材根的路径>   # 采集品原图、处理结果图等

manifest 记录格式版本、导出时间、源 workspace、素材根目录、每张表的列 / 主键 / 行数 / sha256。
逐行 JSONL 而不是直接搬 SQLite 文件：合并必须逐行判断新旧，整库文件无法合并；
同时避免把会话、令牌、许可、机器指纹等本机凭证带出去。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

logger = logging.getLogger("wh_local.business_sync")

FORMAT = "mainpg-business-sync"
SCHEMA_VERSION = 1
ARCHIVE_SUFFIX = ".mainpgsync"

EXPORT_DIR_NAME = ".business-sync-export"
UPLOAD_DIR_NAME = ".business-sync-upload"

#: 采集品（商品处理）素材根目录，与运行时保持一致：数据库同级目录下。
ASSET_DIR_NAME = "product-processing-assets"
#: 素材在同步包内的前缀，导入时按相对路径还原到新机器的素材根目录。
ASSET_MEMBER_PREFIX = "assets/"

#: 跨账号复制时文本主键的命名空间：同一包重复导入会得到同样的新 id，避免重复行。
COPY_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "mainpg/business-sync/copy-v1")
#: 整型主键按目标工作区分配固定偏移段，偏移段大小。
COPY_OFFSET_BLOCK = 1_000_000_000

#: 单张表 jsonl 的体积上限：挡住「误把整库/素材塞进来」的异常包。
MAX_TABLE_BYTES = 512 * 1024 * 1024

Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class TableSpec:
    """一张同步表的合并规则。"""

    name: str
    #: 用于命中已有行的列（不含 workspace_id，workspace 会在合并前统一重映射）。
    key_columns: tuple[str, ...]
    #: 新旧判定的时间列；为空表示「存在即不覆盖」。
    time_column: str | None = None
    #: 按日期范围导出时使用的业务日期列（如 order_time / stat_date）。
    #: 为空表示配置类表，始终完整导出。
    date_column: str | None = None
    #: 不随包导出 / 不写入的列（凭证、机器实例、自增主键等）。
    exclude_columns: tuple[str, ...] = ()
    #: 存放本机绝对路径的列：导出时按这些列收集素材，导入时改写为新机器路径。
    path_columns: tuple[str, ...] = ()
    #: 跨账号复制时需要跟着父表主键一起改写的列：(本表列, 父表, 父表列)。
    copy_links: tuple[tuple[str, str, str], ...] = ()
    #: lww=时间新者胜；claims=首见取小、末见取大；insert_only=只补缺不覆盖。
    mode: str = "lww"
    note: str = ""


TABLE_REGISTRY: dict[str, TableSpec] = {
    "order_profit_batches": TableSpec(
        "order_profit_batches", ("id",), "updated_at", date_column="captured_at", note="采集批次"
    ),
    "order_profit_items": TableSpec(
        "order_profit_items",
        ("id",),
        "updated_at",
        date_column="order_time",
        copy_links=(("batch_id", "order_profit_batches", "id"),),
        note="订单明细（含成本、头程、利润）",
    ),
    "order_settlements": TableSpec(
        "order_settlements",
        ("id",),
        "updated_at",
        date_column="arrive_time",
        note="对账结算（按 PO）",
    ),
    "finance_entries": TableSpec(
        "finance_entries", ("id",), "updated_at", date_column="entry_time", note="财务流水"
    ),
    "order_shop_claims": TableSpec(
        "order_shop_claims",
        ("parent_order_sn", "sub_order_sn", "sku_id", "shop_name"),
        None,
        date_column="last_seen_at",
        mode="claims",
        note="店铺认领记录（首见/末见合并）",
    ),
    "order_profit_settings": TableSpec(
        "order_profit_settings",
        ("workspace_id",),
        "updated_at",
        note="汇率/佣金/头程单价（配置表，始终完整导出）",
    ),
    "store_accounts": TableSpec(
        "store_accounts",
        ("id",),
        "updated_at",
        exclude_columns=("password_enc", "instance_tag", "instance_pid"),
        note="店铺账号（配置表，不含密码与实例信息）",
    ),
    "store_metrics": TableSpec(
        "store_metrics",
        ("shop_name",),
        "updated_at",
        date_column="captured_at",
        note="店铺看板指标",
    ),
    "traffic_snapshots": TableSpec(
        "traffic_snapshots", ("id",), "updated_at", date_column="stat_date", note="流量快照"
    ),
    "sales_snapshots": TableSpec(
        "sales_snapshots", ("id",), "updated_at", date_column="stat_date", note="销量快照"
    ),
    "daily_selection_runs": TableSpec(
        "daily_selection_runs",
        ("run_id",),
        "updated_at",
        date_column="created_at",
        note="每日选品批次",
    ),
    "daily_selection_candidates": TableSpec(
        "daily_selection_candidates",
        ("run_id", "candidate_id"),
        "updated_at",
        date_column="created_at",
        note="选品候选",
    ),
    "daily_selection_handoffs": TableSpec(
        "daily_selection_handoffs",
        ("handoff_id",),
        "created_at",
        date_column="created_at",
        copy_links=(("idempotency_key", "daily_selection_handoffs", "idempotency_key"),),
        note="选品交接",
    ),
    "plugin_onebound_capture_batches": TableSpec(
        "plugin_onebound_capture_batches",
        ("batch_id",),
        "updated_at",
        date_column="created_at",
        note="OneBound 采集批次",
    ),
    "plugin_onebound_capture_items": TableSpec(
        "plugin_onebound_capture_items",
        ("batch_id", "offer_id"),
        "updated_at",
        date_column="created_at",
        copy_links=(
            ("batch_id", "plugin_onebound_capture_batches", "batch_id"),
            ("draft_id", "product_processing_drafts", "id"),
        ),
        note="OneBound 采集明细",
    ),
    "product_processing_tasks": TableSpec(
        "product_processing_tasks", ("id",), "updated_at", date_column="created_at", note="商品处理任务"
    ),
    "product_processing_task_items": TableSpec(
        "product_processing_task_items",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(
            ("task_id", "product_processing_tasks", "id"),
            ("product_draft_id", "product_processing_drafts", "id"),
        ),
        note="任务明细（单个采集品）",
    ),
    "product_processing_drafts": TableSpec(
        "product_processing_drafts",
        ("id",),
        "updated_at",
        date_column="created_at",
        path_columns=("image_path",),
        copy_links=(
            ("handoff_id", "daily_selection_handoffs", "handoff_id"),
            ("handoff_idempotency_key", "daily_selection_handoffs", "idempotency_key"),
        ),
        note="采集品草稿（含标题/成本/申报价）",
    ),
    "product_processing_source_images": TableSpec(
        "product_processing_source_images",
        ("id",),
        "created_at",
        date_column="created_at",
        path_columns=("local_path",),
        copy_links=(
            ("product_draft_id", "product_processing_drafts", "id"),
            ("task_id", "product_processing_tasks", "id"),
        ),
        note="采集品原图",
    ),
    "product_processing_media_assets": TableSpec(
        "product_processing_media_assets",
        ("id",),
        "updated_at",
        date_column="created_at",
        path_columns=("managed_path",),
        note="素材文件登记（随包迁移图片）",
    ),
    "product_processing_media_bindings": TableSpec(
        "product_processing_media_bindings",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(
            ("asset_id", "product_processing_media_assets", "id"),
            ("product_draft_id", "product_processing_drafts", "id"),
            ("task_id", "product_processing_tasks", "id"),
            ("task_item_id", "product_processing_task_items", "id"),
        ),
        note="素材与采集品的绑定",
    ),
    "product_processing_preview_image_assets": TableSpec(
        "product_processing_preview_image_assets",
        ("id",),
        "updated_at",
        date_column="created_at",
        path_columns=("managed_path",),
        copy_links=(
            ("task_id", "product_processing_tasks", "id"),
            ("product_draft_id", "product_processing_drafts", "id"),
            ("media_asset_id", "product_processing_media_assets", "id"),
            ("source_asset_id", "product_processing_media_assets", "id"),
        ),
        note="预览图素材",
    ),
    "product_processing_preview_publications": TableSpec(
        "product_processing_preview_publications",
        ("workspace_id", "content_hash"),
        "updated_at",
        date_column="created_at",
        note="预览图发布记录",
    ),
    "product_processing_dimension_batches": TableSpec(
        "product_processing_dimension_batches",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(("source_task_id", "product_processing_tasks", "id"),),
        note="尺寸图批次",
    ),
    "product_processing_dimension_items": TableSpec(
        "product_processing_dimension_items",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(
            ("batch_id", "product_processing_dimension_batches", "id"),
            ("task_id", "product_processing_tasks", "id"),
            ("task_item_id", "product_processing_task_items", "id"),
            ("product_draft_id", "product_processing_drafts", "id"),
            ("selected_source_asset_id", "product_processing_preview_image_assets", "id"),
            ("render_asset_id", "product_processing_dimension_assets", "id"),
        ),
        note="尺寸图条目",
    ),
    "product_processing_dimension_assets": TableSpec(
        "product_processing_dimension_assets",
        ("id",),
        "created_at",
        date_column="created_at",
        path_columns=("managed_path",),
        copy_links=(
            ("item_id", "product_processing_dimension_items", "id"),
            ("source_media_asset_id", "product_processing_media_assets", "id"),
        ),
        note="尺寸图素材",
    ),
    "product_processing_dimension_change_sets": TableSpec(
        "product_processing_dimension_change_sets",
        ("id",),
        "created_at",
        date_column="created_at",
        copy_links=(
            ("batch_id", "product_processing_dimension_batches", "id"),
            ("source_task_id", "product_processing_tasks", "id"),
        ),
        note="尺寸图修改集",
    ),
    "product_processing_dimension_change_items": TableSpec(
        "product_processing_dimension_change_items",
        ("id",),
        "created_at",
        date_column="created_at",
        copy_links=(
            ("change_set_id", "product_processing_dimension_change_sets", "id"),
            ("dimension_item_id", "product_processing_dimension_items", "id"),
            ("product_draft_id", "product_processing_drafts", "id"),
        ),
        note="尺寸图修改项",
    ),
    "product_processing_handoff_receipts": TableSpec(
        "product_processing_handoff_receipts",
        ("id",),
        "created_at",
        date_column="created_at",
        copy_links=(
            ("product_draft_id", "product_processing_drafts", "id"),
            ("handoff_id", "daily_selection_handoffs", "handoff_id"),
            ("idempotency_key", "daily_selection_handoffs", "idempotency_key"),
        ),
        note="选品交接回执",
    ),
    "product_processing_stage_receipts": TableSpec(
        "product_processing_stage_receipts",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(("task_item_id", "product_processing_task_items", "id"),),
        note="处理阶段回执",
    ),
    "product_processing_prompt_templates": TableSpec(
        "product_processing_prompt_templates",
        ("id",),
        "updated_at",
        note="处理提示词模板（配置表，始终完整导出）",
    ),
    "product_sourcing_sources": TableSpec(
        "product_sourcing_sources",
        ("id",),
        "updated_at",
        date_column="created_at",
        note="货源关联",
    ),
    "product_sourcing_source_images": TableSpec(
        "product_sourcing_source_images",
        ("id",),
        "created_at",
        date_column="created_at",
        copy_links=(("source_id", "product_sourcing_sources", "id"),),
        note="货源自定义图片",
    ),
    "product_sourcing_deleted": TableSpec(
        "product_sourcing_deleted",
        ("workspace_id", "skc"),
        "deleted_at",
        date_column="deleted_at",
        note="台账已删除商品墓碑（防止导入后重新出现）",
    ),
    "product_item_site_overrides": TableSpec(
        "product_item_site_overrides",
        ("workspace_id", "skc"),
        "updated_at",
        note="商品站点手动覆盖（配置，始终完整导出）",
    ),
    "product_item_store_overrides": TableSpec(
        "product_item_store_overrides",
        ("workspace_id", "skc"),
        "updated_at",
        note="商品店铺手动覆盖（配置，始终完整导出）",
    ),
    "product_declared_prices": TableSpec(
        "product_declared_prices",
        ("id",),
        "updated_at",
        date_column="created_at",
        copy_links=(("batch_id", "plugin_onebound_capture_batches", "batch_id"),),
        note="申报价",
    ),
    "product_declared_price_selections": TableSpec(
        "product_declared_price_selections",
        ("workspace_id", "skc"),
        "updated_at",
        note="申报价 SKU 选择（配置，始终完整导出）",
    ),
    "product_declared_price_exclusions": TableSpec(
        "product_declared_price_exclusions",
        ("workspace_id", "skc", "sku_ref"),
        "updated_at",
        note="申报价 SKU 排除项（配置，始终完整导出）",
    ),
    "product_market_links": TableSpec(
        "product_market_links",
        ("workspace_id", "skc", "market", "site"),
        "updated_at",
        note="商品主档与市场商品绑定（配置，始终完整导出）",
    ),
    "product_listing_states": TableSpec(
        "product_listing_states",
        ("workspace_id", "skc"),
        "updated_at",
        note="上架标题与状态（配置，始终完整导出）",
    ),
    "profit_activity_records": TableSpec(
        "profit_activity_records",
        ("site_code", "skc"),
        "updated_at",
        exclude_columns=("id",),
        date_column="created_at",
        note="利润活动档案（按站点+SKC 命中）",
    ),
    "profit_activity_sites": TableSpec(
        "profit_activity_sites",
        ("workspace_id", "site_code"),
        "updated_at",
        exclude_columns=("id",),
        note="自定义站点与费用配置（配置，始终完整导出）",
    ),
    "profit_activity_settings": TableSpec(
        "profit_activity_settings",
        ("workspace_id",),
        "updated_at",
        exclude_columns=("id", "save_root"),
        note="利润活动参数（不含本机保存目录）",
    ),
}


class SyncError(Exception):
    """同步包或合并过程中的可预期错误（路由层转 400）。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _app_version() -> str:
    try:
        from .config import APP_VERSION

        return str(APP_VERSION)
    except Exception:  # noqa: BLE001 - 版本只用于提示
        return ""


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.Error:
        return []
    return [str(row[1]) for row in rows]


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _local_workspace_id(conn: sqlite3.Connection) -> str:
    """目标机的 workspace。桌面端一个用户只有一个，取最早创建的那行。"""
    try:
        row = conn.execute(
            "SELECT workspace_id FROM workspaces ORDER BY created_at, workspace_id LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row and row[0] else ""


def _parse_ts(value: Any) -> float | None:
    """把 ISO / SQLite 时间字符串统一成 epoch 秒。解析失败返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return None
        moment = parsed
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return moment.timestamp()


def _is_future(epoch: float | None) -> bool:
    """明显来自时钟错乱（> 1 天以后）的时间不参与覆盖，避免把本机数据顶掉。"""
    return epoch is not None and epoch > (time.time() + 86400)


def _normalize_date_range(date_from: str | None, date_to: str | None) -> tuple[str | None, str | None]:
    """校验 YYYY-MM-DD 日期范围；两端都为空表示全量。"""
    def parse(value: str | None) -> str | None:
        text = (value or "").strip()
        if not text:
            return None
        try:
            return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise SyncError(f"日期格式应为 YYYY-MM-DD：{text}") from exc

    start, end = parse(date_from), parse(date_to)
    if (start and not end) or (end and not start):
        raise SyncError("按日期导出时，开始日期和结束日期都要填写")
    if start and end and start > end:
        raise SyncError("开始日期不能晚于结束日期")
    return start, end


def _zip_member_allowed(name: str, tables: Iterable[str]) -> bool:
    if name == "manifest.json":
        return True
    if not name.startswith("data/") or not name.endswith(".jsonl"):
        return False
    table = name[len("data/") : -len(".jsonl")]
    return table in set(tables) and "/" not in table and ".." not in table


def _quoted(columns: Iterable[str]) -> str:
    return ", ".join('"' + column + '"' for column in columns)


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def _assignments(columns: Iterable[str]) -> str:
    return ", ".join('"' + column + '" = ?' for column in columns)


def _conditions(columns: Iterable[str]) -> str:
    return " AND ".join('"' + column + '" = ?' for column in columns)


def _date_filter(
    spec: TableSpec,
    columns: Iterable[str],
    date_from: str | None,
    date_to: str | None,
    workspace_id: str | None = None,
) -> tuple[str, list[Any]]:
    """生成行级过滤条件：账号工作区（可选）+ 业务日期范围（可选）。

    传入 ``workspace_id`` 时只同步该账号自己的数据，避免把同机其他账号的
    草稿 / 订单一起打进包；配置类表没有业务日期列，但仍按工作区过滤。
    """
    available = set(columns)
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id and "workspace_id" in available:
        clauses.append('"workspace_id" = ?')
        params.append(workspace_id)
    if spec.date_column and date_from and date_to and spec.date_column in available:
        # 时间列混有 "YYYY-MM-DD HH:MM:SS" 与 ISO "T" 两种格式，截日期前缀比较最稳。
        clauses.append(f'substr("{spec.date_column}", 1, 10) BETWEEN ? AND ?')
        params.extend([date_from, date_to])
    if not clauses:
        return "", []
    return " WHERE " + " AND ".join(clauses), params


def _asset_root(db_path: Path) -> Path:
    """采集品素材根目录，与运行时一致：数据库同级目录下的 product-processing-assets。"""
    return db_path.parent / ASSET_DIR_NAME


def _path_clause(spec: TableSpec, columns: Iterable[str]) -> tuple[str, str]:
    """返回（可用路径列, 非空条件）；没有可用路径列时列名为空。"""
    available = set(columns)
    for column in spec.path_columns:
        if column in available:
            return column, f'"{column}" IS NOT NULL AND "{column}" <> \'\''
    return "", ""


def _asset_summary(
    conn: sqlite3.Connection,
    specs: Iterable[TableSpec],
    date_from: str | None,
    date_to: str | None,
    workspace_id: str | None = None,
) -> tuple[int, int]:
    """按包内行统计素材数量与体积（用于导出前预览，不做磁盘遍历）。"""
    files = 0
    total_bytes = 0
    for spec in specs:
        columns = _table_columns(conn, spec.name)
        path_column, path_clause = _path_clause(spec, columns)
        if not path_column:
            continue
        where_sql, params = _date_filter(
            spec, columns, date_from, date_to, workspace_id
        )
        clause = f" WHERE {path_clause}"
        if where_sql:
            clause += " AND " + where_sql.replace(" WHERE ", "", 1)
        try:
            files += int(
                conn.execute(f'SELECT COUNT(1) FROM "{spec.name}"{clause}', params).fetchone()[0]
            )
            if "byte_size" in set(columns):
                total_bytes += int(
                    conn.execute(
                        f'SELECT COALESCE(SUM(CAST(byte_size AS INTEGER)), 0) '
                        f'FROM "{spec.name}"{clause}',
                        params,
                    ).fetchone()[0]
                    or 0
                )
        except sqlite3.Error:
            continue
    return files, total_bytes


def _collect_asset_files(
    conn: sqlite3.Connection,
    root: Path,
    specs: Iterable[TableSpec],
    date_from: str | None,
    date_to: str | None,
    workspace_id: str | None = None,
) -> list[tuple[Path, str]]:
    """收集包内行引用的素材文件，返回（本地路径, 相对素材根的路径）。

    只带素材根目录内的文件；目录形式的路径会递归展开。
    """
    found: set[Path] = set()
    for spec in specs:
        columns = _table_columns(conn, spec.name)
        path_column, _ = _path_clause(spec, columns)
        if not path_column:
            continue
        where_sql, params = _date_filter(
            spec, columns, date_from, date_to, workspace_id
        )
        sql = f'SELECT "{path_column}" FROM "{spec.name}"{where_sql}'
        for (value,) in conn.execute(sql, params):
            text = str(value or "").strip()
            if not text:
                continue
            path = Path(text)
            try:
                if path.is_file():
                    found.add(path)
                elif path.is_dir():
                    found.update(child for child in path.rglob("*") if child.is_file())
            except OSError:
                continue
    files: list[tuple[Path, str]] = []
    # 按日期导出时，素材行可能比草稿晚一两天创建；这里顺着绑定关系补上，
    # 避免导出的采集品在新电脑上缺图。
    for table, column in (
        ("product_processing_media_bindings", "asset_id"),
        ("product_processing_preview_image_assets", "media_asset_id"),
        ("product_processing_dimension_assets", "source_media_asset_id"),
    ):
        spec = TABLE_REGISTRY.get(table)
        if spec is None:
            continue
        columns = _table_columns(conn, table)
        if column not in columns:
            continue
        where_sql, params = _date_filter(
            spec, columns, date_from, date_to, workspace_id
        )
        for (asset_id,) in conn.execute(
            f'SELECT "{column}" FROM "{table}"{where_sql}', params
        ):
            if not asset_id:
                continue
            for (managed,) in conn.execute(
                'SELECT managed_path FROM product_processing_media_assets WHERE id = ?',
                (asset_id,),
            ):
                text = str(managed or "").strip()
                if not text:
                    continue
                path = Path(text)
                try:
                    if path.is_file():
                        found.add(path)
                    elif path.is_dir():
                        found.update(child for child in path.rglob("*") if child.is_file())
                except OSError:
                    continue
    for path in found:
        try:
            relative = path.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            continue  # 素材根目录之外的文件不随包迁移，避免带出无关路径
        files.append((path, relative.as_posix()))
    return files


def _remap_path_prefix(value: Any, old_root: str, new_root: str) -> Any:
    """把旧机器素材根目录前缀替换为新机器根目录。"""
    if not old_root or not new_root or not isinstance(value, str):
        return value
    if value == old_root:
        return new_root
    prefix = old_root.rstrip("\\/") + os.sep
    if value.startswith(prefix):
        return new_root + value[len(old_root):]
    prefix_alt = old_root.rstrip("\\/") + "/"
    if value.startswith(prefix_alt):
        return new_root + value[len(old_root):]
    return value


# --------------------------------------------------------------------------- #
# 清单 / 导出
# --------------------------------------------------------------------------- #
def collect_sync_plan(
    db_path: Path,
    date_from: str | None = None,
    date_to: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """界面用的同步清单：包含哪些表、各多少行、哪些列不随包走。

    传入日期范围时，行数统计与导出一样按各表的业务日期列过滤；
    传入 ``workspace_id`` 时只统计当前登录账号自己的数据。
    """
    date_from, date_to = _normalize_date_range(date_from, date_to)
    tables: list[dict[str, Any]] = []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        existing = _table_names(conn)
        for spec in TABLE_REGISTRY.values():
            entry: dict[str, Any] = {
                "table": spec.name,
                "note": spec.note,
                "key_columns": list(spec.key_columns),
                "time_column": spec.time_column,
                "date_column": spec.date_column,
                "excluded_columns": list(spec.exclude_columns),
                "rows": 0,
                "available": spec.name in existing,
            }
            if spec.name in existing:
                try:
                    columns = _table_columns(conn, spec.name)
                    where_sql, params = _date_filter(
                        spec, columns, date_from, date_to, workspace_id
                    )
                    entry["filtered"] = bool(where_sql)
                    entry["rows"] = int(
                        conn.execute(
                            f'SELECT COUNT(1) FROM "{spec.name}"{where_sql}', params
                        ).fetchone()[0]
                    )
                except sqlite3.Error:
                    entry["rows"] = 0
            tables.append(entry)
        workspace = workspace_id or _local_workspace_id(conn)
        available_specs = [spec for spec in TABLE_REGISTRY.values() if spec.name in existing]
        asset_files, asset_bytes = _asset_summary(
            conn, available_specs, date_from, date_to, workspace_id
        )
    finally:
        conn.close()
    return {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "app_version": _app_version(),
        "database": str(db_path),
        "workspace_id": workspace,
        "date_from": date_from,
        "date_to": date_to,
        "asset_root": str(_asset_root(db_path)),
        "asset_files": asset_files,
        "asset_bytes": asset_bytes,
        "tables": tables,
        "total_rows": sum(item["rows"] for item in tables),
    }


def export_package(
    db_path: Path,
    out_path: Path,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    workspace_id: str | None = None,
    on_progress: Progress | None = None,
) -> dict[str, Any]:
    """把注册表内的业务表与采集品素材打成 ``.mainpgsync``，不含凭证。

    ``date_from`` / ``date_to``（YYYY-MM-DD，含首尾）给定时，只导出各表业务日期
    落在范围内（含首尾）的行；``workspace_id`` 给定时只导出该账号自己的数据。
    表数据流式写入 zip；采集品图片按引用关系收集后以不压缩方式追加。
    """
    report = on_progress or (lambda *_: None)
    date_from, date_to = _normalize_date_range(date_from, date_to)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    entries: list[dict[str, Any]] = []
    manifest: dict[str, Any] = {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        existing = _table_names(conn)
        specs = [spec for spec in TABLE_REGISTRY.values() if spec.name in existing]
        workspace = workspace_id or _local_workspace_id(conn)
        report("准备导出", 0, len(specs) + 1)
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for index, spec in enumerate(specs, start=1):
                    columns = [
                        column
                        for column in _table_columns(conn, spec.name)
                        if column not in spec.exclude_columns
                    ]
                    where_sql, params = _date_filter(
                        spec, columns, date_from, date_to, workspace_id
                    )
                    column_sql = _quoted(columns)
                    digest = hashlib.sha256()
                    written = 0
                    total_bytes = 0
                    with archive.open(f"data/{spec.name}.jsonl", "w") as member:
                        for row in conn.execute(
                            f'SELECT {column_sql} FROM "{spec.name}"{where_sql}', params
                        ):
                            chunk = (
                                json.dumps(dict(row), ensure_ascii=False, default=str) + "\n"
                            ).encode("utf-8")
                            digest.update(chunk)
                            member.write(chunk)
                            total_bytes += len(chunk)
                            written += 1
                    entries.append(
                        {
                            "table": spec.name,
                            "note": spec.note,
                            "file": f"data/{spec.name}.jsonl",
                            "columns": columns,
                            "key_columns": list(spec.key_columns),
                            "time_column": spec.time_column,
                            "date_column": spec.date_column,
                            "filtered": bool(where_sql),
                            "mode": spec.mode,
                            "rows": written,
                            "bytes": total_bytes,
                            "sha256": digest.hexdigest(),
                        }
                    )
                    report(f"导出 {spec.name}", index, len(specs) + 1)
                asset_root = _asset_root(db_path)
                asset_files = _collect_asset_files(
                    conn, asset_root, specs, date_from, date_to, workspace_id
                )
                asset_bytes = 0
                packed = 0
                for path, relative in asset_files:
                    try:
                        archive.write(
                            path,
                            ASSET_MEMBER_PREFIX + relative,
                            compress_type=zipfile.ZIP_STORED,
                        )
                        asset_bytes += path.stat().st_size
                        packed += 1
                    except OSError:
                        continue
                report(f"打包采集品素材 {packed} 个", len(specs) + 1, len(specs) + 1)
                manifest = {
                    "format": FORMAT,
                    "schema_version": SCHEMA_VERSION,
                    "app_version": _app_version(),
                    "exported_at": _now(),
                    "workspace_id": workspace,
                    "date_from": date_from,
                    "date_to": date_to,
                    "asset_root": str(asset_root),
                    "asset_files": packed,
                    "asset_bytes": asset_bytes,
                    "tables": entries,
                    "total_rows": sum(entry["rows"] for entry in entries),
                }
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                )
                report("写入清单", len(specs) + 1, len(specs) + 1)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    finally:
        conn.close()
    tmp_path.replace(out_path)
    return {
        "path": str(out_path),
        "bytes": out_path.stat().st_size,
        "tables": len(entries),
        "rows": sum(entry["rows"] for entry in entries),
        "asset_files": packed,
        "asset_bytes": asset_bytes,
        "workspace_id": workspace,
        "manifest": manifest,
    }


# --------------------------------------------------------------------------- #
# 合并导入
# --------------------------------------------------------------------------- #
def _load_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        raw = archive.read("manifest.json")
    except KeyError as exc:
        raise SyncError("同步包缺少 manifest.json，请确认选择的是本功能导出的业务数据包") from exc
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError("同步包 manifest.json 损坏，无法解析") from exc
    if manifest.get("format") != FORMAT:
        raise SyncError("不是 MainPG 业务数据同步包（format 不匹配）")
    if int(manifest.get("schema_version") or 0) != SCHEMA_VERSION:
        raise SyncError(
            f"同步包格式版本 {manifest.get('schema_version')} 与当前程序 "
            f"{SCHEMA_VERSION} 不一致，请升级后再导入"
        )
    return manifest


def _copy_offset(conn: sqlite3.Connection, target_workspace: str, source_workspace: str) -> int:
    """给「目标工作区 ← 来源工作区」分配固定的整型主键偏移段。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS business_sync_workspace_offsets (
            target_workspace_id TEXT NOT NULL,
            source_workspace_id TEXT NOT NULL,
            id_offset INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (target_workspace_id, source_workspace_id)
        )
        """
    )
    row = conn.execute(
        "SELECT id_offset FROM business_sync_workspace_offsets "
        "WHERE target_workspace_id = ? AND source_workspace_id = ?",
        (target_workspace, source_workspace),
    ).fetchone()
    if row is not None:
        return int(row[0])
    max_row = conn.execute(
        "SELECT COALESCE(MAX(id_offset), 0) FROM business_sync_workspace_offsets"
    ).fetchone()
    # 注意：id_offset 存的就是偏移值本身，递增一个块即可。历史上这里写成
    # ``(已有偏移 + 1) * COPY_OFFSET_BLOCK``，第二次导入会变成 1e9 * 1e9 ≈ 1e18，
    # 超过前端 JS 的安全整数上限（2^53），导致草稿 id 被四舍五入后删不掉、打不开。
    offset = int(max_row[0]) + COPY_OFFSET_BLOCK
    conn.execute(
        "INSERT INTO business_sync_workspace_offsets "
        "(target_workspace_id, source_workspace_id, id_offset) VALUES (?, ?, ?)",
        (target_workspace, source_workspace, offset),
    )
    return offset


def _column_type(conn: sqlite3.Connection, table: str, column: str) -> str:
    for row in conn.execute(f'PRAGMA table_info("{table}")'):
        if str(row["name"]) == column:
            return str(row["type"] or "").upper()
    return ""


def _pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = list(conn.execute(f'PRAGMA table_info("{table}")'))
    return [str(row["name"]) for row in rows if int(row["pk"] or 0) > 0]


def _copy_id_value(
    value: Any,
    *,
    parent_table: str,
    parent_column: str,
    target_workspace: str,
    source_workspace: str,
    int_offset: int,
    column_type: str,
) -> Any:
    """跨账号复制时给主键/引用列生成新值，保证旧账号数据保留且可重复导入。"""
    if value is None or value == "":
        return value
    if "INT" in column_type:
        try:
            return int(value) + int_offset
        except (TypeError, ValueError):
            return value
    digest = uuid.uuid5(
        COPY_ID_NAMESPACE,
        f"{target_workspace}|{source_workspace}|{parent_table}|{parent_column}|{value}",
    )
    return str(digest)
def _merge_table(
    conn: sqlite3.Connection,
    spec: TableSpec,
    payload: dict[str, Any],
    rows: list[dict[str, Any]],
    local_workspace: str,
    *,
    source_workspace: str = "",
    int_offset: int = 0,
) -> dict[str, Any]:
    local_columns = set(_table_columns(conn, spec.name))
    if not local_columns:
        return {"table": spec.name, "skipped_reason": "目标机没有该表", "inserted": 0, "updated": 0, "skipped": 0, "conflict": 0}
    columns = [c for c in payload.get("columns") or [] if c in local_columns]
    missing_columns = [c for c in payload.get("columns") or [] if c not in local_columns]
    key_columns = [c for c in (payload.get("key_columns") or spec.key_columns) if c in columns]
    if not key_columns:
        return {"table": spec.name, "skipped_reason": "缺少可用于匹配的键列", "inserted": 0, "updated": 0, "skipped": 0, "conflict": 0}
    time_column = payload.get("time_column") or spec.time_column
    if time_column and time_column not in columns:
        time_column = None

    # 跨账号复制：源工作区与目标工作区不同，需要给主键和引用列换新值，
    # 否则会和旧账号已有的同主键行冲突，被当成“同一行”全部跳过。
    copy_mode = bool(source_workspace and local_workspace and source_workspace != local_workspace)
    pk_columns = _pk_columns(conn, spec.name)
    # workspace_id 是隔离键，不能当成业务主键改写；组合主键（含 workspace）同样跳过。
    single_pk = (
        pk_columns[0]
        if len(pk_columns) == 1 and pk_columns[0] != "workspace_id" and pk_columns[0] in columns
        else ""
    )
    pk_type = _column_type(conn, spec.name, single_pk) if single_pk else ""
    link_types: dict[tuple[str, str], str] = {}

    def remap(column: str, value: Any, parent_table: str, parent_column: str) -> Any:
        if not copy_mode:
            return value
        type_key = (parent_table, parent_column)
        if type_key not in link_types:
            link_types[type_key] = _column_type(conn, parent_table, parent_column)
        return _copy_id_value(
            value,
            parent_table=parent_table,
            parent_column=parent_column,
            target_workspace=local_workspace,
            source_workspace=source_workspace,
            int_offset=int_offset,
            column_type=link_types[type_key],
        )

    select_columns = list(dict.fromkeys(key_columns + ([time_column] if time_column else [])))
    select_sql = _quoted(select_columns)
    local_index: dict[tuple[Any, ...], dict[str, Any]] = {}
    index_where = ""
    index_params: list[Any] = []
    if copy_mode and "workspace_id" in local_columns:
        index_where = " WHERE workspace_id = ?"
        index_params.append(local_workspace)
    for row in conn.execute(f'SELECT {select_sql} FROM "{spec.name}"{index_where}', index_params):
        local_index[tuple(row[: len(key_columns)])] = {
            "ts": row[len(key_columns)] if time_column else None
        }

    mode = payload.get("mode") or spec.mode
    stats = {"table": spec.name, "inserted": 0, "updated": 0, "skipped": 0, "conflict": 0}
    if missing_columns:
        stats["missing_columns"] = missing_columns

    def key_of(row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in key_columns)

    insert_columns = list(columns)
    insert_sql = (
        f'INSERT INTO "{spec.name}" ({_quoted(insert_columns)}) '
        f"VALUES ({_placeholders(len(insert_columns))})"
    )
    update_columns = [c for c in insert_columns if c not in key_columns]
    update_sql = (
        f'UPDATE "{spec.name}" SET {_assignments(update_columns)} '
        f"WHERE {_conditions(key_columns)}"
        if update_columns
        else ""
    )

    def insert_row() -> bool:
        """插入一行；唯一键冲突（如重复的任务幂等键）时跳过而不是中断整表。"""
        try:
            conn.execute(insert_sql, [row.get(c) for c in insert_columns])
            return True
        except sqlite3.IntegrityError:
            stats["skipped"] += 1
            return False

    for raw in rows:
        row = dict(raw)
        if local_workspace and "workspace_id" in row:
            row["workspace_id"] = local_workspace
        if copy_mode:
            if single_pk:
                row[single_pk] = remap(single_pk, row.get(single_pk), spec.name, single_pk)
            for column, parent_table, parent_column in spec.copy_links:
                if column in row:
                    row[column] = remap(column, row.get(column), parent_table, parent_column)
        key = key_of(row)
        current = local_index.get(key)
        if mode == "claims":
            first = row.get("first_seen_at")
            last = row.get("last_seen_at")
            if current is None:
                if not insert_row():
                    continue
                local_index[key] = {"ts": None}
                stats["inserted"] += 1
                continue
            # 复合键行在 local_index 里只存了时间占位，这里回读避免误覆盖。
            existing = conn.execute(
                f'SELECT first_seen_at, last_seen_at FROM "{spec.name}" WHERE {_conditions(key_columns)}',
                list(key),
            ).fetchone()
            if existing is None:
                if not insert_row():
                    continue
                stats["inserted"] += 1
                continue
            new_first = min(
                [value for value in (existing[0], first) if value], key=lambda v: _parse_ts(v) or 0
            )
            new_last = max(
                [value for value in (existing[1], last) if value], key=lambda v: _parse_ts(v) or 0
            )
            if new_first != existing[0] or new_last != existing[1]:
                conn.execute(
                    f'UPDATE "{spec.name}" SET first_seen_at = ?, last_seen_at = ? WHERE '
                    + " AND ".join(f'"{c}" = ?' for c in key_columns),
                    [new_first, new_last, *key],
                )
                stats["updated"] += 1
            else:
                stats["skipped"] += 1
            continue

        incoming_ts = _parse_ts(row.get(time_column)) if time_column else None
        if _is_future(incoming_ts):
            stats["conflict"] += 1
            continue
        if current is None:
            if not insert_row():
                continue
            local_index[key] = {"ts": row.get(time_column) if time_column else None}
            stats["inserted"] += 1
            continue
        if not time_column:
            stats["skipped"] += 1
            continue
        local_ts = _parse_ts(current["ts"])
        if incoming_ts is None or local_ts is None:
            if incoming_ts is not None and local_ts is None:
                conn.execute(update_sql, [row.get(c) for c in update_columns] + list(key))
                stats["updated"] += 1
            else:
                stats["skipped"] += 1
            continue
        if incoming_ts > local_ts:
            conn.execute(update_sql, [row.get(c) for c in update_columns] + list(key))
            stats["updated"] += 1
        else:
            stats["skipped"] += 1
    return stats


def _extract_assets(
    archive: zipfile.ZipFile, root: Path, on_progress: Progress
) -> tuple[int, int]:
    """把包内素材还原到本机素材根目录，返回（文件数, 字节数）。"""
    members = [
        name
        for name in archive.namelist()
        if name.startswith(ASSET_MEMBER_PREFIX) and not name.endswith("/")
    ]
    if not members:
        return 0, 0
    root.mkdir(parents=True, exist_ok=True)
    root_resolved = root.resolve()
    files = 0
    total_bytes = 0
    for index, name in enumerate(members, start=1):
        relative = name[len(ASSET_MEMBER_PREFIX):]
        target = (root / relative).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError:
            continue  # zip-slip 防护：越界路径直接丢弃
        info = archive.getinfo(name)
        if target.exists() and target.stat().st_size == info.file_size:
            files += 1
            total_bytes += info.file_size
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink, length=1024 * 1024)
            files += 1
            total_bytes += info.file_size
        if index % 200 == 0:
            on_progress(f"还原采集品素材 {index}/{len(members)}", index, len(members))
    on_progress(f"还原采集品素材 {files} 个", len(members), len(members))
    return files, total_bytes


def merge_package(
    archive_path: Path,
    db_path: Path,
    *,
    data_dir: Path | None = None,
    target_workspace_id: str | None = None,
    on_progress: Progress | None = None,
) -> dict[str, Any]:
    """把业务数据包合并进目标库：只覆盖更旧的行，不需要重启。

    ``target_workspace_id`` 是导入账号自己的工作区，包内所有行都会重映射到它，
    这样 A 账号的包不会被导入到 B 账号（也避免同机其他账号看到）。
    """
    report = on_progress or (lambda *_: None)
    if data_dir is not None and (data_dir / ".migration-pending").exists():
        raise SyncError("检测到待重启生效的整机迁移包，请先重启工作台完成替换后再做数据同步")
    if not zipfile.is_zipfile(archive_path):
        raise SyncError("文件不是有效的业务数据同步包")

    results: list[dict[str, Any]] = []
    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise SyncError("同步包已损坏，无法打开") from exc
    with archive:
        manifest = _load_manifest(archive)
        entries = [entry for entry in manifest.get("tables") or [] if entry.get("table") in TABLE_REGISTRY]
        report("校验同步包", 0, len(entries) + 1)
        payloads: list[tuple[TableSpec, dict[str, Any], list[dict[str, Any]]]] = []
        for entry in entries:
            name = entry["file"]
            if not _zip_member_allowed(name, TABLE_REGISTRY):
                continue
            data = archive.read(name)
            if len(data) > MAX_TABLE_BYTES:
                raise SyncError(f"{name} 超过单表 512MB 上限")
            if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
                raise SyncError(f"{name} 校验失败（sha256 不匹配），同步包可能损坏")
            rows = [
                json.loads(line)
                for line in data.decode("utf-8").splitlines()
                if line.strip()
            ]
            payloads.append((TABLE_REGISTRY[entry["table"]], entry, rows))

        old_asset_root = str(manifest.get("asset_root") or "")
        new_asset_root = str(_asset_root(db_path))
        asset_files, asset_bytes = _extract_assets(archive, Path(new_asset_root), report)

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        local_workspace = target_workspace_id or _local_workspace_id(conn)
        source_workspace = str(manifest.get("workspace_id") or "")
        copy_mode = bool(source_workspace and source_workspace != local_workspace)
        int_offset = (
            _copy_offset(conn, local_workspace, source_workspace) if copy_mode else 0
        )
        total = len(payloads)
        for index, (spec, payload, rows) in enumerate(payloads, start=1):
            if old_asset_root and old_asset_root != new_asset_root:
                rows = [
                    {
                        column: _remap_path_prefix(value, old_asset_root, new_asset_root)
                        for column, value in row.items()
                    }
                    for row in rows
                ]
            try:
                with conn:
                    stats = _merge_table(
                        conn,
                        spec,
                        payload,
                        rows,
                        local_workspace,
                        source_workspace=source_workspace,
                        int_offset=int_offset,
                    )
                stats["rows"] = len(rows)
                results.append(stats)
            except sqlite3.Error as exc:
                conn.rollback()
                logger.exception("合并表 %s 失败", spec.name)
                raise SyncError(f"合并 {spec.name} 失败：{exc}") from exc
            report(f"合并 {spec.name}", index, total)
        report("完成", total, total)
    finally:
        conn.close()

    return {
        "workspace_id": local_workspace,
        "exported_at": manifest.get("exported_at"),
        "app_version": manifest.get("app_version"),
        "asset_files": asset_files,
        "asset_bytes": asset_bytes,
        "tables": results,
        "inserted": sum(item.get("inserted", 0) for item in results),
        "updated": sum(item.get("updated", 0) for item in results),
        "skipped": sum(item.get("skipped", 0) for item in results),
        "conflict": sum(item.get("conflict", 0) for item in results),
    }


# --------------------------------------------------------------------------- #
# 后台任务
# --------------------------------------------------------------------------- #
class SyncJobs:
    """极简后台任务表：单线程跑一件同步任务，前端轮询进度。"""

    def __init__(self, data_dir: Path, db_path: Path | None):
        self.data_dir = data_dir
        self.db_path = db_path
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _new(self, kind: str) -> dict[str, Any]:
        job = {
            "job_id": uuid.uuid4().hex,
            "kind": kind,
            "state": "running",
            "phase": "准备中",
            "done": 0,
            "total": 0,
            "message": "",
            "result": None,
            "created_at": _now(),
        }
        with self._lock:
            running = [j for j in self._jobs.values() if j["state"] == "running"]
            if running:
                raise RuntimeError("已有同步任务正在进行，请等它结束再开始新的任务")
            self._jobs[job["job_id"]] = job
            finished = [j for j in self._jobs.values() if j["state"] != "running"]
            if len(finished) > 20:
                finished.sort(key=lambda j: str(j.get("created_at") or ""))
                for stale in finished[: len(finished) - 20]:
                    self._jobs.pop(stale["job_id"], None)
        return job

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def _progress(self, job: dict[str, Any]) -> Progress:
        def report(phase: str, done: int, total: int) -> None:
            with self._lock:
                job["phase"] = phase
                job["done"] = done
                job["total"] = total

        return report

    def _finish(self, job: dict[str, Any], state: str, message: str, result: Any) -> None:
        with self._lock:
            job["state"] = state
            job["message"] = message
            job["result"] = result

    def start_export(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        if self.db_path is None:
            raise RuntimeError("当前环境没有可导出的本地数据库")
        date_from, date_to = _normalize_date_range(date_from, date_to)
        job = self._new("export")
        export_dir = self.data_dir / EXPORT_DIR_NAME
        stamp = time.strftime("%Y%m%d-%H%M%S")
        scope = f"{date_from}_{date_to}-" if date_from and date_to else ""
        out_path = export_dir / f"MainPG-business-sync-{scope}{stamp}{ARCHIVE_SUFFIX}"

        def run() -> None:
            try:
                export_dir.mkdir(parents=True, exist_ok=True)
                for stale in export_dir.glob(f"*{ARCHIVE_SUFFIX}"):
                    stale.unlink(missing_ok=True)
                result = export_package(
                    self.db_path,
                    out_path,
                    date_from=date_from,
                    date_to=date_to,
                    workspace_id=workspace_id,
                    on_progress=self._progress(job),
                )
                self._finish(job, "done", "", result)
            except Exception as exc:  # noqa: BLE001 - 失败要落回 job
                logger.exception("导出业务数据包失败")
                self._finish(job, "failed", str(exc), None)

        threading.Thread(target=run, name="business-sync-export", daemon=True).start()
        return dict(job)

    def start_import(
        self, archive_path: Path, workspace_id: str | None = None
    ) -> dict[str, Any]:
        if self.db_path is None:
            raise RuntimeError("当前环境没有可导入的本地数据库")
        job = self._new("import")

        def run() -> None:
            try:
                result = merge_package(
                    archive_path,
                    self.db_path,
                    data_dir=self.data_dir,
                    target_workspace_id=workspace_id,
                    on_progress=self._progress(job),
                )
                archive_path.unlink(missing_ok=True)
                self._finish(job, "done", "", result)
            except Exception as exc:  # noqa: BLE001
                logger.exception("合并业务数据包失败")
                self._finish(job, "failed", str(exc), None)

        threading.Thread(target=run, name="business-sync-import", daemon=True).start()
        return dict(job)
