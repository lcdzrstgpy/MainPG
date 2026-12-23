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
        assets: list[dict[str, Any]] = []
        if block in {"", BLOCK_COLLECT}:
            assets.extend(self._collect_assets(workspace))
        if block in {"", BLOCK_POD}:
            assets.extend(self._pod_assets(workspace))

        key = _text(keyword).casefold()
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

    def _collect_assets(self, workspace_id: str) -> list[dict[str, Any]]:
        """产品处理/精选处理共用的草稿池素材（预览图资产 + 规范媒体资产）。"""
        root = self._product_assets.root
        items: dict[str, dict[str, Any]] = {}
        connection = self._connect()
        try:
            try:
                rows = connection.execute(
                    """SELECT a.id, a.product_draft_id, a.origin, a.source_kind, a.managed_path,
                              a.content_type, a.byte_size, a.width, a.height, a.availability,
                              a.public_url, a.updated_at,
                              d.skc AS skc, d.title AS title
                       FROM product_processing_preview_image_assets a
                       LEFT JOIN product_processing_drafts d ON d.id = a.product_draft_id
                       WHERE a.workspace_id = ?""",
                    (workspace_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                managed = _text(row["managed_path"])
                filename = Path(managed).name if managed else f"{_text(row['id'])}.{_suffix(row['content_type'])}"
                url = _text(row["public_url"])
                if not url and managed and _inside(root, managed):
                    rel = os.path.relpath(os.path.normpath(managed), os.path.normpath(str(root)))
                    url = f"/pp-media/{rel.replace(os.sep, '/')}"
                items[_text(row["id"])] = {
                    "id": _text(row["id"]),
                    "block": BLOCK_COLLECT,
                    "origin": _text(row["origin"]) or "generated",
                    "kind": _text(row["source_kind"]) or "preview",
                    "filename": filename,
                    "path": managed,
                    "content_type": _text(row["content_type"]),
                    "byte_size": int(row["byte_size"] or 0),
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "preview_url": url,
                    "public_url": _text(row["public_url"]),
                    "owner": _text(row["skc"]) or _text(row["title"]) or f"草稿#{row['product_draft_id']}",
                    "owner_id": _text(row["skc"]),
                    "status": _text(row["availability"]),
                    "updated_at": _text(row["updated_at"]),
                    "exportable": bool(managed and _inside(root, managed)),
                }
            try:
                media_rows = connection.execute(
                    """SELECT id, origin, content_hash, managed_path, content_type, byte_size, width, height,
                              status, updated_at
                       FROM product_processing_media_assets WHERE workspace_id = ?""",
                    (workspace_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                media_rows = []
            for row in media_rows:
                media_id = _text(row["id"])
                if media_id in items:
                    continue
                managed = _text(row["managed_path"])
                filename = Path(managed).name if managed else f"{media_id}.{_suffix(row['content_type'])}"
                items[media_id] = {
                    "id": media_id,
                    "block": BLOCK_COLLECT,
                    "origin": _text(row["origin"]) or "source",
                    "kind": "media",
                    "filename": filename,
                    "path": managed,
                    "content_type": _text(row["content_type"]),
                    "byte_size": int(row["byte_size"] or 0),
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "preview_url": "",
                    "public_url": "",
                    "owner": _text(row["content_hash"])[:12] or media_id,
                    "owner_id": "",
                    "status": _text(row["status"]),
                    "updated_at": _text(row["updated_at"]),
                    "exportable": bool(managed and _inside(root, managed)),
                }
        finally:
            connection.close()
        # 只有「本地可读」的素材才出现在面板里：素材库导出的也是这些。
        return [item for item in items.values() if item["exportable"]]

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
        """按素材 ID 读文件：返回 (内容, 文件名, MIME)。"""
        wanted = _text(asset_id)
        for item in (*self._collect_assets(_text(workspace_id)), *self._pod_assets(_text(workspace_id))):
            if item["id"] != wanted:
                continue
            path = self._asset_path(item)
            return path.read_bytes(), item["filename"], item["content_type"] or _guess_content_type(item["filename"])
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


def _suffix(content_type: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/bmp": "bmp",
    }.get(_text(content_type).lower(), "png")


def _inside(root: Path, raw_path: str) -> bool:
    # 纯字符串规范化比较：素材表有一万七千多行，逐行 Path.resolve 会拖到几十秒。
    try:
        target = os.path.normcase(os.path.abspath(os.path.normpath(raw_path)))
        base = os.path.normcase(os.path.abspath(os.path.normpath(str(root))))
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
