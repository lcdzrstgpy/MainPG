"""商品数据管理：只读聚合产品处理 / 精选处理 / POD 定制上传的素材。

素材来源两套独立表，这里只做统一投影与 zip 导入导出，不写回来源模块：

- ``采集生图``：``product_processing_preview_image_assets``（产品处理与精选处理共用草稿池素材）
  + ``product_processing_media_assets``（源图/生成图的规范资产）。
- ``pod生图``：``pod_customization_assets``（模板图、六视图、自由定制参考图、复刻/裂变素材）。

区块标签直接由来源推导（``BLOCK_COLLECT`` / ``BLOCK_POD``），不额外落库：
两个来源模块本来就没有「这一步属于哪个板块」的字段，草稿池也是共用的。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote

from ..product_processing.infrastructure.assets import ProductProcessingAssets

BLOCK_COLLECT = "采集生图"
BLOCK_POD = "pod生图"
BLOCKS: tuple[str, ...] = (BLOCK_COLLECT, BLOCK_POD)

# POD 素材种类 → 中文展示（前端按 label 分组，未知 kind 原样显示）。
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

MANIFEST_NAME = "manifest.json"


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _guess_content_type(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    if suffix == ".gif":
        return "image/gif"
    if suffix == ".bmp":
        return "image/bmp"
    return "image/png"


class ProductDataManagementService:
    """素材聚合 + 资源导入导出。"""

    def __init__(
        self,
        *,
        database_path: str | Path,
        pod_assets_root: str | Path,
        product_assets_root: str | Path | None = None,
        product_assets: ProductProcessingAssets | None = None,
    ) -> None:
        self._database_path = str(database_path)
        self._pod_root = Path(pod_assets_root).resolve()
        # 必须与产品处理模块用同一个素材根目录（main.py 传的是 db 同级的
        # product-processing-assets），否则 managed_path 的越界校验会把素材全挡掉。
        self._product_assets = product_assets or ProductProcessingAssets(
            Path(product_assets_root) if product_assets_root else None
        )

    # ---- 读 ----

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def _owner_names(
        self, connection: sqlite3.Connection, draft_ids: Iterable[int]
    ) -> dict[int, tuple[str, str]]:
        """按草稿 id 批量解析 (skc, 展示名)：展示名 SKC 优先，其次标题，最后 草稿#N。

        只为当前页/当前命中集解析，不再在聚合里把整张 product_processing_drafts JOIN 一遍。
        """
        ids = [int(item) for item in dict.fromkeys(draft_ids) if item]
        if not ids:
            return {}
        resolved: dict[int, tuple[str, str]] = {}
        # SQLite 默认最多 999 个绑定参数，按 400 一批查。
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            params = {f"id_{index}": value for index, value in enumerate(chunk)}
            placeholders = ", ".join(":" + name for name in params)
            try:
                rows = connection.execute(
                    f"SELECT id, skc, title FROM product_processing_drafts WHERE id IN ({placeholders})",
                    params,
                ).fetchall()
            except sqlite3.OperationalError:
                break
            for row in rows:
                draft_id = int(row["id"])
                skc = _text(row["skc"])
                resolved[draft_id] = (skc, skc or _text(row["title"]) or f"草稿#{draft_id}")
        return resolved

    def list_assets(
        self,
        workspace_id: str,
        *,
        block: str = "",
        keyword: str = "",
        origin: str = "",
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        workspace = _text(workspace_id)
        key = _text(keyword).casefold()
        if not key:
            # 列表主路径（无关键字搜索）直接在 SQLite 里过滤 + 排序 + 分页 + 分组统计，
            # 只把当前页（通常 60 行）构造成 dict；不再把 1.8 万条素材全部读进 Python。
            return self._list_assets_paged(
                workspace, block=block, origin=origin, limit=limit, offset=offset
            )
        assets: list[dict[str, Any]] = []
        if block in {"", BLOCK_COLLECT}:
            assets.extend(self._collect_assets(workspace))
        if block in {"", BLOCK_POD}:
            assets.extend(self._pod_assets(workspace))

        if key:
            assets = [
                item
                for item in assets
                if any(key in _text(item.get(field)).casefold() for field in ("filename", "owner", "origin"))
            ]
        if origin:
            assets = [item for item in assets if item["origin"] == origin]
        assets.sort(key=lambda item: (item["block"], item["updated_at"]), reverse=False)
        assets.sort(key=lambda item: item["updated_at"], reverse=True)

        counts = {
            BLOCK_COLLECT: sum(1 for item in assets if item["block"] == BLOCK_COLLECT),
            BLOCK_POD: sum(1 for item in assets if item["block"] == BLOCK_POD),
        }
        origins: dict[str, int] = {}
        for item in assets:
            origins[item["origin"]] = origins.get(item["origin"], 0) + 1
        page = assets[offset : offset + limit]
        return {
            "items": page,
            "total": len(assets),
            "counts": counts,
            "origins": origins,
            "offset": offset,
            "limit": limit,
        }

    def _list_assets_paged(
        self,
        workspace_id: str,
        *,
        block: str = "",
        origin: str = "",
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        """列表主路径：SQL 侧只取轻量列做过滤/排序/计数，当前页再按主键取详情。

        避免把 1.8 万条素材全部构造成 dict、逐个算文件名和相对路径。
        """
        root = self._product_assets.root
        root_base = _norm_base(root)
        like_patterns = _root_like_patterns(root)
        origin_filter = _text(origin)
        meta: list[tuple[str, str, str, str, int]] = []  # (updated_at, block, origin, id, kind)
        connection = self._connect()
        try:
            if block in {"", BLOCK_COLLECT}:
                preview_sql = """SELECT id, origin, managed_path, updated_at
                                 FROM product_processing_preview_image_assets
                                 WHERE workspace_id = ?
                                   AND (managed_path LIKE ? ESCAPE '\\' OR managed_path LIKE ? ESCAPE '\\')"""
                preview_params: list[Any] = [workspace_id, *like_patterns]
                if origin_filter:
                    preview_sql += " AND origin = ?"
                    preview_params.append(origin_filter)
                try:
                    preview_rows = connection.execute(preview_sql, preview_params).fetchall()
                except sqlite3.OperationalError:
                    preview_rows = []
                preview_ids: set[str] = set()
                for row in preview_rows:
                    row_id = str(row["id"] or "").strip()
                    managed = str(row["managed_path"] or "").strip()
                    if not managed or not _inside_base(root_base, managed):
                        continue
                    preview_ids.add(row_id)
                    meta.append(
                        (
                            str(row["updated_at"] or "").strip(),
                            BLOCK_COLLECT,
                            str(row["origin"] or "").strip() or "generated",
                            row_id,
                            0,
                        )
                    )
                # 预览/媒体 id 去重在 Python 侧用 preview_ids 做（预览表只命中几千行），
                # SQL 里再套 NOT EXISTS 子查询会为每行回查预览表，实测白耗 ~0.1s。
                media_sql = """SELECT m.id, m.origin, m.managed_path, m.updated_at
                               FROM product_processing_media_assets m
                               WHERE m.workspace_id = ?
                                 AND (m.managed_path LIKE ? ESCAPE '\\' OR m.managed_path LIKE ? ESCAPE '\\')"""
                media_params: list[Any] = [workspace_id, *like_patterns]
                if origin_filter:
                    media_sql += " AND m.origin = ?"
                    media_params.append(origin_filter)
                try:
                    media_rows = connection.execute(media_sql, media_params).fetchall()
                except sqlite3.OperationalError:
                    media_rows = []
                for row in media_rows:
                    row_id = str(row["id"] or "").strip()
                    if row_id in preview_ids:
                        continue
                    managed = str(row["managed_path"] or "").strip()
                    if not managed or not _inside_base(root_base, managed):
                        continue
                    meta.append(
                        (
                            str(row["updated_at"] or "").strip(),
                            BLOCK_COLLECT,
                            str(row["origin"] or "").strip() or "source",
                            row_id,
                            1,
                        )
                    )
            if block in {"", BLOCK_POD}:
                for item in self._pod_assets(workspace_id):
                    if origin_filter and item["origin"] != origin_filter:
                        continue
                    meta.append(
                        (str(item.get("updated_at") or ""), BLOCK_POD, item["origin"], item["id"], 2)
                    )
        finally:
            connection.close()

        # 与全量聚合保持同样的排序：updated_at 倒序；同时间戳时按 block 升序（稳定排序）。
        meta.sort(key=lambda entry: entry[1])
        meta.sort(key=lambda entry: entry[0], reverse=True)

        counts = {
            BLOCK_COLLECT: sum(1 for entry in meta if entry[1] == BLOCK_COLLECT),
            BLOCK_POD: sum(1 for entry in meta if entry[1] == BLOCK_POD),
        }
        origins: dict[str, int] = {}
        for entry in meta:
            origins[entry[2]] = origins.get(entry[2], 0) + 1

        page_meta = meta[offset : offset + limit]
        page_items = self._hydrate_meta(workspace_id, page_meta)
        return {
            "items": page_items,
            "total": len(meta),
            "counts": counts,
            "origins": origins,
            "offset": offset,
            "limit": limit,
        }

    def _hydrate_meta(
        self, workspace_id: str, page_meta: Sequence[tuple[str, str, str, str, int]]
    ) -> list[dict[str, Any]]:
        """按主键补齐当前页的展示字段（文件名、路径、预览地址、归属等）。"""
        root = self._product_assets.root
        root_base = _norm_base(root)
        root_raw = str(root).rstrip("\\/")
        root_raw_lower = root_raw.casefold()
        root_raw_len = len(root_raw)

        def _fast_rel(managed: str) -> str:
            lowered = managed.casefold()
            if lowered.startswith(root_raw_lower + "\\") or lowered.startswith(root_raw_lower + "/"):
                # 相对路径不能带前导分隔符：旧实现用 os.path.relpath 给出 "outputs/..."，
                # 拼 /pp-media/ 时多一个斜杠会变成 /pp-media//outputs/...
                return managed[root_raw_len:].lstrip("\\/").replace("\\", "/")
            return os.path.relpath(os.path.normpath(managed), os.path.normpath(str(root))).replace(os.sep, "/")

        preview_ids = [entry[3] for entry in page_meta if entry[4] == 0]
        media_ids = [entry[3] for entry in page_meta if entry[4] == 1]
        pod_ids = [entry[3] for entry in page_meta if entry[4] == 2]
        details: dict[str, dict[str, Any]] = {}
        owner_by_draft: dict[int, tuple[str, str]] = {}
        if preview_ids or media_ids:
            connection = self._connect()
            try:
                for chunk in _chunks(preview_ids, 400):
                    placeholders = ", ".join("?" for _ in chunk)
                    try:
                        rows = connection.execute(
                            f"""SELECT id, product_draft_id, origin, source_kind, managed_path,
                                       content_type, byte_size, width, height, availability,
                                       public_url, updated_at
                                FROM product_processing_preview_image_assets
                                WHERE id IN ({placeholders})""",
                            chunk,
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    for row in rows:
                        row_id = str(row["id"] or "").strip()
                        managed = str(row["managed_path"] or "").strip()
                        if not managed or not _inside_base(root_base, managed):
                            continue
                        content_type = str(row["content_type"] or "").strip()
                        public_url = str(row["public_url"] or "").strip()
                        # 不走自有图床：本地文件可直接预览时优先本地路径。
                        url = f"/pp-media/{_fast_rel(managed)}"
                        details[row_id] = {
                            "id": row_id,
                            "block": BLOCK_COLLECT,
                            "origin": str(row["origin"] or "").strip() or "generated",
                            "kind": str(row["source_kind"] or "").strip() or "preview",
                            "filename": _fast_basename(managed) or f"{row_id}.{_suffix(content_type)}",
                            "path": managed,
                            "content_type": content_type,
                            "byte_size": int(row["byte_size"] or 0),
                            "width": int(row["width"] or 0),
                            "height": int(row["height"] or 0),
                            "preview_url": url,
                            "public_url": public_url,
                            "owner": f"草稿#{row['product_draft_id']}",
                            "owner_id": "",
                            "status": str(row["availability"] or "").strip(),
                            "updated_at": str(row["updated_at"] or "").strip(),
                            "exportable": True,
                            "_draft_id": int(row["product_draft_id"] or 0),
                        }
                draft_ids = [item["_draft_id"] for item in details.values() if item.get("_draft_id")]
                if draft_ids:
                    owner_by_draft = self._owner_names(connection, draft_ids)
                for chunk in _chunks(media_ids, 400):
                    placeholders = ", ".join("?" for _ in chunk)
                    try:
                        rows = connection.execute(
                            f"""SELECT id, origin, content_hash, managed_path, content_type, byte_size, width, height,
                                       status, updated_at
                                FROM product_processing_media_assets
                                WHERE id IN ({placeholders})""",
                            chunk,
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    for row in rows:
                        row_id = str(row["id"] or "").strip()
                        if row_id in details:
                            continue
                        managed = str(row["managed_path"] or "").strip()
                        if not managed or not _inside_base(root_base, managed):
                            continue
                        content_type = str(row["content_type"] or "").strip()
                        details[row_id] = {
                            "id": row_id,
                            "block": BLOCK_COLLECT,
                            "origin": str(row["origin"] or "").strip() or "source",
                            "kind": "media",
                            "filename": _fast_basename(managed) or f"{row_id}.{_suffix(content_type)}",
                            "path": managed,
                            "content_type": content_type,
                            "byte_size": int(row["byte_size"] or 0),
                            "width": int(row["width"] or 0),
                            "height": int(row["height"] or 0),
                            "preview_url": "",
                            "public_url": "",
                            "owner": str(row["content_hash"] or "").strip()[:12] or row_id,
                            "owner_id": "",
                            "status": str(row["status"] or "").strip(),
                            "updated_at": str(row["updated_at"] or "").strip(),
                            "exportable": True,
                        }
            finally:
                connection.close()
        for item in details.values():
            draft_id = item.pop("_draft_id", 0)
            if draft_id:
                skc, owner = owner_by_draft.get(draft_id, ("", f"草稿#{draft_id}"))
                item["owner"] = owner
                item["owner_id"] = skc
        if pod_ids:
            pod_map = {item["id"]: item for item in self._pod_assets(workspace_id)}
            for pod_id in pod_ids:
                pod_item = pod_map.get(pod_id)
                if pod_item is not None:
                    details[pod_id] = pod_item
        return [details[entry[3]] for entry in page_meta if entry[3] in details]

    def _collect_assets(self, workspace_id: str) -> list[dict[str, Any]]:
        """产品处理/精选处理共用的草稿池素材（预览图资产 + 规范媒体资产）。

        只保留本地可读（managed_path 在素材根目录内）的条目：先按路径前缀粗过滤，
        再只为命中的预览行批量解析草稿归属，避免整表 LEFT JOIN + 上万行 Path/字符串处理。
        """
        root = self._product_assets.root
        root_base = _norm_base(root)
        root_lower = root_base.casefold()
        root_raw = str(root).rstrip("\\/")
        root_raw_lower = root_raw.casefold()
        like_patterns = _root_like_patterns(root)
        # 前缀长度按各自原串长度计算：Windows 下 casefold 可能改变长度，
        # 用 root_raw_lower 长度切 managed 会错位。
        root_raw_len = len(root_raw)
        root_base_len = len(root_base)

        def _fast_inside(managed: str) -> bool:
            """面向热循环的根目录校验：命中前缀快路径时不做 Path/壳层 API 调用。"""
            if not managed:
                return False
            lowered = managed.casefold()
            if lowered.startswith(root_lower) and len(managed) > root_base_len:
                if managed[root_base_len] == os.sep:
                    return True
            if os.path.isabs(managed) and ".." not in managed:
                return False
            return _inside_base(root_base, managed)

        def _fast_rel(managed: str) -> str:
            """等价于 relpath(normpath, root)，只做前缀裁剪（两套分隔符都兜住）。"""
            lowered = managed.casefold()
            if lowered.startswith(root_raw_lower + "\\") or lowered.startswith(root_raw_lower + "/"):
                return managed[root_raw_len:].lstrip("\\/").replace("\\", "/")
            return os.path.relpath(os.path.normpath(managed), os.path.normpath(str(root))).replace(os.sep, "/")

        items: dict[str, dict[str, Any]] = {}
        connection = self._connect()
        try:
            try:
                rows = connection.execute(
                    """SELECT id, product_draft_id, origin, source_kind, managed_path,
                              content_type, byte_size, width, height, availability,
                              public_url, updated_at
                       FROM product_processing_preview_image_assets
                       WHERE workspace_id = ?
                         AND (managed_path LIKE ? ESCAPE '\\' OR managed_path LIKE ? ESCAPE '\\')""",
                    (workspace_id, *like_patterns),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            kept: list[sqlite3.Row] = []
            for row in rows:
                managed = str(row["managed_path"] or "").strip()
                if not managed or not _fast_inside(managed):
                    continue
                kept.append(row)
            owners: dict[int, tuple[str, str]] = {}
            if kept:
                owners = self._owner_names(
                    connection,
                    [int(row["product_draft_id"] or 0) for row in kept if row["product_draft_id"]],
                )
            for row in kept:
                row_id = str(row["id"] or "").strip()
                managed = str(row["managed_path"] or "").strip()
                content_type = str(row["content_type"] or "").strip()
                filename = _fast_basename(managed) or f"{row_id}.{_suffix(content_type)}"
                public_url = str(row["public_url"] or "").strip()
                # 不走自有图床：本地文件可直接预览时优先本地路径。
                url = f"/pp-media/{_fast_rel(managed)}"
                draft_id = row["product_draft_id"]
                skc, owner = owners.get(int(draft_id or 0), ("", f"草稿#{draft_id}"))
                items[row_id] = {
                    "id": row_id,
                    "block": BLOCK_COLLECT,
                    "origin": str(row["origin"] or "").strip() or "generated",
                    "kind": str(row["source_kind"] or "").strip() or "preview",
                    "filename": filename,
                    "path": managed,
                    "content_type": content_type,
                    "byte_size": int(row["byte_size"] or 0),
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "preview_url": url,
                    "public_url": public_url,
                    "owner": owner,
                    "owner_id": skc,
                    "status": str(row["availability"] or "").strip(),
                    "updated_at": str(row["updated_at"] or "").strip(),
                    "exportable": True,
                }
            try:
                media_rows = connection.execute(
                    """SELECT id, origin, content_hash, managed_path, content_type, byte_size, width, height,
                              status, updated_at
                       FROM product_processing_media_assets m
                       WHERE m.workspace_id = ?
                         AND (m.managed_path LIKE ? ESCAPE '\\' OR m.managed_path LIKE ? ESCAPE '\\')""",
                    (workspace_id, *like_patterns),
                ).fetchall()
            except sqlite3.OperationalError:
                media_rows = []
            for row in media_rows:
                media_id = str(row["id"] or "").strip()
                if media_id in items:
                    continue
                managed = str(row["managed_path"] or "").strip()
                if not managed or not _fast_inside(managed):
                    continue
                content_type = str(row["content_type"] or "").strip()
                filename = _fast_basename(managed) or f"{media_id}.{_suffix(content_type)}"
                items[media_id] = {
                    "id": media_id,
                    "block": BLOCK_COLLECT,
                    "origin": str(row["origin"] or "").strip() or "source",
                    "kind": "media",
                    "filename": filename,
                    "path": managed,
                    "content_type": content_type,
                    "byte_size": int(row["byte_size"] or 0),
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "preview_url": "",
                    "public_url": "",
                    "owner": str(row["content_hash"] or "").strip()[:12] or media_id,
                    "owner_id": "",
                    "status": str(row["status"] or "").strip(),
                    "updated_at": str(row["updated_at"] or "").strip(),
                    "exportable": True,
                }
        finally:
            connection.close()
        return list(items.values())

    def _pod_assets(self, workspace_id: str) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            try:
                rows = connection.execute(
                    """SELECT asset_id, kind, filename, relative_path, content_type, byte_size,
                              width, height, sha256, created_at
                       FROM pod_customization_assets WHERE workspace_id = ?""",
                    (workspace_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        finally:
            connection.close()
        items: list[dict[str, Any]] = []
        for row in rows:
            relative = _text(row["relative_path"])
            target = (self._pod_root / relative).resolve() if relative else None
            if target is None or self._pod_root not in target.parents or not target.is_file():
                continue
            items.append(
                {
                    "id": _text(row["asset_id"]),
                    "block": BLOCK_POD,
                    "origin": _text(row["kind"]) or "template",
                    "kind": _text(row["kind"]),
                    "filename": _text(row["filename"]) or target.name,
                    "path": relative,
                    "content_type": _text(row["content_type"]),
                    "byte_size": int(row["byte_size"] or 0),
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "preview_url": f"/pod-customization/assets/{quote(_text(row['asset_id']))}/content",
                    "public_url": "",
                    "owner": _text(row["kind"]) or "template",
                    "owner_id": "",
                    "status": "ready",
                    "updated_at": _text(row["created_at"]),
                    "exportable": True,
                }
            )
        return items

    def read_asset(self, workspace_id: str, asset_id: str) -> tuple[bytes, str, str]:
        """按素材 ID 读文件：返回 (内容, 文件名, MIME)。

        直接按主键定位单行（预览资产 → 媒体资产 → POD 资产），不再为每张缩略图
        把整个素材库聚合一遍（此前单张约 1.9s，列表页 60 张会直接拖垮后端）。
        """
        wanted = _text(asset_id)
        workspace = _text(workspace_id)
        if not wanted:
            raise LookupError("素材不存在")
        root = self._product_assets.root
        root_base = _norm_base(root)
        connection = self._connect()
        try:
            try:
                row = connection.execute(
                    """SELECT id, workspace_id, managed_path, content_type
                       FROM product_processing_preview_image_assets WHERE id = ?""",
                    (wanted,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = None
            preview_found = row is not None and str(row["workspace_id"] or "").strip() == workspace
            if preview_found:
                managed = _text(row["managed_path"])
                if managed and _inside_base(root_base, managed):
                    content_type = _text(row["content_type"])
                    filename = os.path.basename(managed) or f"{wanted}.{_suffix(content_type)}"
                    path = self._product_assets.require_managed_file(managed)
                    return path.read_bytes(), filename, content_type or _guess_content_type(filename)
            if not preview_found:
                try:
                    media = connection.execute(
                        """SELECT id, workspace_id, managed_path, content_type
                           FROM product_processing_media_assets WHERE id = ?""",
                        (wanted,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    media = None
                if media is not None and str(media["workspace_id"] or "").strip() == workspace:
                    managed = _text(media["managed_path"])
                    if managed and _inside_base(root_base, managed):
                        content_type = _text(media["content_type"])
                        filename = os.path.basename(managed) or f"{wanted}.{_suffix(content_type)}"
                        path = self._product_assets.require_managed_file(managed)
                        return path.read_bytes(), filename, content_type or _guess_content_type(filename)
            try:
                pod = connection.execute(
                    """SELECT asset_id, workspace_id, filename, relative_path, content_type
                       FROM pod_customization_assets WHERE asset_id = ?""",
                    (wanted,),
                ).fetchone()
            except sqlite3.OperationalError:
                pod = None
            if pod is not None and str(pod["workspace_id"] or "").strip() == workspace:
                relative = _text(pod["relative_path"])
                target = (self._pod_root / relative).resolve() if relative else None
                if target is not None and self._pod_root in target.parents and target.is_file():
                    filename = _text(pod["filename"]) or target.name
                    content_type = _text(pod["content_type"]) or _guess_content_type(filename)
                    return target.read_bytes(), filename, content_type
        finally:
            connection.close()
        raise LookupError("素材不存在")

    def _asset_path(self, item: Mapping[str, Any]) -> Path:
        if item["block"] == BLOCK_POD:
            target = (self._pod_root / _text(item["path"])).resolve()
            if self._pod_root not in target.parents:
                raise ValueError("POD 素材路径越界")
            return target
        return self._product_assets.require_managed_file(_text(item["path"]))

    # ---- 导出 / 导入 ----

    def export_archive(
        self,
        workspace_id: str,
        *,
        block: str = "",
        ids: Sequence[str] | None = None,
    ) -> bytes:
        """导出 zip：manifest.json + assets/<区块>/<文件>。"""
        wanted = {_text(value) for value in ids or [] if _text(value)}
        listed = self.list_assets(_text(workspace_id), block=block, limit=1_000_000)
        entries: list[dict[str, Any]] = []
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            used: set[str] = set()
            for item in listed["items"]:
                if wanted and item["id"] not in wanted:
                    continue
                try:
                    content = self._asset_path(item).read_bytes()
                except (OSError, ValueError):
                    continue
                digest = hashlib.sha256(content).hexdigest()
                name = _unique_name(item["filename"], digest, used)
                member = f"assets/{item['block']}/{name}"
                archive.writestr(member, content)
                entries.append(
                    {
                        "block": item["block"],
                        "origin": item["origin"],
                        "kind": item["kind"],
                        "owner": item["owner"],
                        "filename": item["filename"],
                        "content_type": item["content_type"] or _guess_content_type(item["filename"]),
                        "width": item["width"],
                        "height": item["height"],
                        "sha256": digest,
                        "archive_path": member,
                        "public_url": item["public_url"],
                    }
                )
            manifest = {
                "kind": "product-data-assets",
                "version": 1,
                "workspace_id": _text(workspace_id),
                "exported_at": _now(),
                "blocks": list(BLOCKS),
                "assets": entries,
            }
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
        return buffer.getvalue()

    def import_archive(
        self,
        workspace_id: str,
        data: bytes,
        *,
        filename: str = "",
        block: str = "",
    ) -> dict[str, Any]:
        """导入同格式 zip（或单个图片）：采集生图进产品处理素材，pod生图进 POD 素材。"""
        workspace = _text(workspace_id)
        summary: dict[str, Any] = {
            "block": block,
            "collect": {"added": 0, "skipped": 0, "failed": 0},
            "pod": {"added": 0, "skipped": 0, "failed": 0},
            "warnings": [],
        }
        members = self._extract_members(data, filename)
        for block_name, payload, original in members:
            target_block = block if block in BLOCKS else block_name
            if target_block not in BLOCKS:
                target_block = BLOCK_COLLECT
            bucket = "pod" if target_block == BLOCK_POD else "collect"
            try:
                if target_block == BLOCK_POD:
                    self._import_pod_asset(workspace, payload, filename=original, block_name=block_name)
                else:
                    self._import_collect_asset(workspace, payload, filename=original)
                summary[bucket]["added"] += 1
            except Exception as error:  # noqa: BLE001 - 单张失败不中断整包导入
                summary[bucket]["failed"] += 1
                summary["warnings"].append(f"{original}: {error}")
        return summary

    def _extract_members(self, data: bytes, filename: str) -> list[tuple[str, bytes, str]]:
        """返回 [(区块, 内容, 文件名)]；非 zip 视为单张图片。"""
        if not data:
            raise ValueError("导入文件为空")
        is_zip = data[:2] == b"PK" or filename.lower().endswith(".zip")
        if not is_zip:
            suffix = Path(filename).suffix.lower()
            if suffix not in _IMAGE_SUFFIXES:
                raise ValueError("只支持 zip 素材包或 png/jpg/webp 图片")
            return [("", data, Path(filename).name or "upload.png")]
        members: list[tuple[str, bytes, str]] = []
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest_paths = set(archive.namelist())
            if MANIFEST_NAME in manifest_paths:
                manifest = json.loads(archive.read(MANIFEST_NAME) or b"{}")
                for entry in manifest.get("assets") or []:
                    path = _text(entry.get("archive_path"))
                    if not path or path not in manifest_paths:
                        continue
                    members.append(
                        (
                            _text(entry.get("block")),
                            archive.read(path),
                            _text(entry.get("filename")) or Path(path).name,
                        )
                    )
                return members
            for name in archive.namelist():
                if name.endswith("/") or Path(name).suffix.lower() not in _IMAGE_SUFFIXES:
                    continue
                block_name = ""
                parts = Path(name).parts
                if len(parts) >= 2 and parts[0] == "assets" and parts[1] in BLOCKS:
                    block_name = parts[1]
                members.append((block_name, archive.read(name), Path(name).name))
        return members

    def _import_collect_asset(self, workspace_id: str, content: bytes, *, filename: str) -> None:
        """采集生图类素材进产品处理素材库（按内容哈希去重）。"""
        path = self._product_assets.save_source_image(content, filename, _guess_content_type(filename))
        # 登记到规范媒体资产表，预检素材库里就能看到（已存在则跳过）。
        origin = "ai_generated" if filename.lower().startswith("gen") else "preview_upload"
        connection = self._connect()
        try:
            digest = hashlib.sha256(content).hexdigest()
            try:
                connection.execute(
                    """INSERT OR IGNORE INTO product_processing_media_assets
                       (id, workspace_id, origin, source_url, source_identity_hash, content_hash, access_token,
                        managed_path, content_type, byte_size, width, height, status, attempt_count,
                        created_at, updated_at)
                       VALUES (?, ?, ?, '', '', ?, ?, ?, ?, ?, 0, 0, 'ready', 0, ?, ?)""",
                    (
                        hashlib.sha1(f"{workspace_id}:{digest}".encode()).hexdigest()[:32],
                        workspace_id,
                        origin,
                        digest,
                        hashlib.sha1(digest.encode()).hexdigest()[:32],
                        str(path),
                        _guess_content_type(filename),
                        len(content),
                        _now(),
                        _now(),
                    ),
                )
                connection.commit()
            except sqlite3.OperationalError:
                # 老库还没有媒体资产表时，文件仍落到素材库目录，不阻塞导入。
                connection.rollback()
        finally:
            connection.close()

    def _import_pod_asset(self, workspace_id: str, content: bytes, *, filename: str, block_name: str) -> None:
        from ..pod_customization.assets import PodAssetStore

        store = PodAssetStore(self._pod_root)
        stored = store.save_image(workspace_id, "import", content)
        kind = "template" if block_name == BLOCK_POD else "import"
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO pod_customization_assets
                   (asset_id, workspace_id, owner_user_id, kind, filename, relative_path, content_type,
                    byte_size, sha256, width, height, created_at)
                   VALUES (?, ?, 'import', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    hashlib.sha1(f"{workspace_id}:{stored.sha256}".encode()).hexdigest()[:32],
                    workspace_id,
                    kind,
                    Path(filename).name[:180],
                    stored.relative_path,
                    stored.content_type,
                    stored.byte_size,
                    stored.sha256,
                    stored.width,
                    stored.height,
                    _now(),
                ),
            )
            connection.commit()
        finally:
            connection.close()

    # ---- 备查清单 ----

    def export_index_csv(self, workspace_id: str, *, block: str = "") -> bytes:
        """素材清单（CSV），给 Excel 里核对用，不包含文件本体。"""
        listed = self.list_assets(_text(workspace_id), block=block, limit=1_000_000)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["区块标签", "所属商品/素材", "文件名", "来源类型", "种类", "尺寸", "大小(字节)", "更新时间", "图床地址"])
        for item in listed["items"]:
            writer.writerow(
                [
                    item["block"],
                    item["owner"],
                    item["filename"],
                    item["origin"],
                    item["kind"],
                    f"{item['width']}x{item['height']}" if item["width"] else "",
                    item["byte_size"],
                    item["updated_at"],
                    item["public_url"],
                ]
            )
        return buffer.getvalue().encode("utf-8-sig")


def _chunks(values: Sequence[str], size: int) -> list[list[str]]:
    return [list(values[start : start + size]) for start in range(0, len(values), size)]


def _fast_basename(path: str) -> str:
    index = max(path.rfind("\\"), path.rfind("/"))
    return path[index + 1 :] if index >= 0 else path


def _suffix(content_type: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/bmp": "bmp",
    }.get(_text(content_type).lower(), "png")


def _norm_base(root: Path) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(root))))


def _root_like_patterns(root: Path) -> tuple[str, str]:
    """``managed_path`` 前缀 LIKE 模式（反斜杠/正斜杠各一份），把根目录过滤下推到 SQL。

    只用来粗筛缩小回表行数；精确的越界校验仍由 ``_inside_base`` 在 Python 侧完成。
    """
    base = str(root).rstrip("\\/")
    escaped = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "\\\\%", escaped.replace("\\\\", "/") + "/%"


def _inside_base(base: str, raw_path: str) -> bool:
    raw = raw_path.strip()
    if not raw:
        return False
    # 快路径：绝大多数行是规范绝对路径，直接做不区分大小写的前缀比较；
    # 每行都 abspath/normcase 会在上万行时吃掉几秒（Windows 上每次都是 WinAPI 调用）。
    if ".." not in raw:
        normalized = raw.replace("/", "\\") if os.sep == "\\" else raw
        if len(normalized) > len(base):
            lowered = normalized.casefold()
            base_lowered = base.casefold()
            if lowered.startswith(base_lowered) and lowered[len(base_lowered)] == os.sep:
                return True
            # 绝对路径但前缀不符：规范化后结果不会变（无 ..），直接判否。
            if os.path.isabs(normalized):
                return False
    try:
        target = os.path.normcase(os.path.abspath(os.path.normpath(raw_path)))
    except (OSError, ValueError):
        return False
    return target == base or target.startswith(base + os.sep)


def _unique_name(filename: str, digest: str, used: set[str]) -> str:
    name = Path(filename).name or f"{digest[:12]}.png"
    if name not in used:
        used.add(name)
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate = f"{stem}-{digest[:8]}{suffix}"
    index = 2
    while candidate in used:
        candidate = f"{stem}-{digest[:8]}-{index}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


__all__ = [
    "BLOCKS",
    "BLOCK_COLLECT",
    "BLOCK_POD",
    "ProductDataManagementService",
]
