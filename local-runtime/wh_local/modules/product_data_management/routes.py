"""商品数据管理 HTTP 路由（/api/product-data）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import Response

from .service import BLOCKS, ProductDataManagementService


def _workspace(value: str) -> str:
    workspace = str(value or "").strip()
    if not workspace:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少 X-Workspace-ID")
    return workspace


def create_product_data_router(service: ProductDataManagementService) -> APIRouter:
    router = APIRouter(prefix="/product-data", tags=["product_data_management"])

    @router.get("/assets")
    def list_assets(
        block: str = Query(default=""),
        keyword: str = Query(default=""),
        origin: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
        workspace: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if block and block not in BLOCKS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"未知区块标签: {block}")
        return service.list_assets(
            _workspace(workspace), block=block, keyword=keyword, origin=origin, limit=limit, offset=offset
        )

    @router.get("/assets/{asset_id}/content")
    def asset_content(
        asset_id: str,
        workspace: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> Response:
        try:
            content, filename, content_type = service.read_asset(_workspace(workspace), asset_id)
        except LookupError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
        return Response(
            content=content,
            media_type=content_type or "application/octet-stream",
            headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}"},
        )

    @router.get("/export")
    def export_archive(
        block: str = Query(default=""),
        ids: str = Query(default=""),
        workspace: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> Response:
        wanted = [value for value in ids.split(",") if value.strip()]
        try:
            payload = service.export_archive(_workspace(workspace), block=block, ids=wanted)
        except ValueError as error:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        name = f"商品数据-{block or '全部'}-{stamp}.zip"
        return Response(
            content=payload,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
        )

    @router.get("/export/index")
    def export_index(
        block: str = Query(default=""),
        workspace: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> Response:
        payload = service.export_index_csv(_workspace(workspace), block=block)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        name = f"商品数据清单-{stamp}.csv"
        return Response(
            content=payload,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
        )

    @router.post("/import")
    async def import_archive(
        request: Request,
        block: str = Query(default=""),
        workspace_header: str = Header(default="", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请选择要导入的文件")
        data = await upload.read()
        filename = str(getattr(upload, "filename", "") or "")
        workspace = str(form.get("workspace") or workspace_header or "local")
        try:
            return service.import_archive(_workspace(workspace), data, filename=filename, block=block)
        except ValueError as error:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error

    return router
