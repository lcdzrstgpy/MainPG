from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, NoReturn

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, Response
from pydantic import ValidationError

from ....customer.contracts import (
    CustomerAuthRejected,
    CustomerAuthUnavailable,
    CustomerBillingPermissionError,
    CustomerBillingProtocolError,
)
from ....customer.local_session import LocalSessionService
from ....customer.remote_client import CustomerAuthClient
from ....session import Actor, actor_from_authorization
from ..batch_billing import MARKETING_BILLING_FEATURE, MARKETING_LINK_POINTS
from ..cache_sweep import ProductProcessingCacheSweep
from ..dimension_canvas_service import DimensionCanvasService
from ..doubao_ark import DoubaoArkClient, DoubaoArkError
from ..infrastructure.assets import ProductProcessingAssets
from ..infrastructure.database import create_database
from ..infrastructure.dimension_canvas_repository import DimensionCanvasRepository
from ..infrastructure.dimension_renderer import DimensionRenderer
from ..infrastructure.repository import ProductProcessingRepository
from ..listing_advice import (
    build_listing_advice_messages,
    deterministic_listing_advice,
    merge_ai_listing_advice,
    prepare_listing_context,
)
from ..server_ai_proxy import server_ai_context
from ..service import (
    COMBO_SCOPE_MAIN,
    COMBO_SCOPE_PROCESS,
    ProductProcessingConflict,
    ProductProcessingNotFound,
    ProductProcessingService,
    ProductProcessingValidationError,
)
from .schemas import (
    BackgroundUploadRequest,
    BatchImagePromptRequest,
    ComboProcessRequest,
    MarketingGenerateRequest,
    ComboSourceAddRequest,
    DailySelectionIntakeRequest,
    DailySelectionHandoffRequest,
    DraftCreateRequest,
    DraftDeleteRequest,
    DraftDirectPublishRequest,
    DraftProcessRequest,
    DraftRestoreRequest,
    DraftSkuAvailabilityRequest,
    DraftUpdateRequest,
    ImagePromptPreviewRequest,
    ListingAdviceRequest,
    MiaoshouExportRequest,
    PreviewAssetImportRequest,
    PreviewExcludeRequest,
    PreviewFinalizeRequest,
    PreviewImageRegenRequest,
    PreviewSaveRequest,
    PromptTemplateRequest,
    PromptUpdateRequest,
    RetryTaskRequest,
    extras,
)
from .dimension_canvas_router import create_dimension_canvas_router


def create_product_processing_router(
    service: ProductProcessingService | None = None,
    *,
    database_url: str | None = None,
    assets_root: Path | None = None,
    customer_sessions: LocalSessionService | None = None,
    remote_customer_auth: CustomerAuthClient | None = None,
    with_lifespan: bool = True,
) -> APIRouter:
    """Create the complete local API used by the Product Processing screen.

    ``with_lifespan``: 同一 service 以多个前缀挂载时，只让其中一个注册带
    lifespan（recover_background_work 启动恢复）。FastAPI 会把每个子
    lifespan 合并进应用，多次注册会并发执行多次恢复，把排队任务重复拉起。
    """
    owned_database = None
    if service is None:
        owned_database = create_database(database_url)
        service = ProductProcessingService(
            ProductProcessingRepository(owned_database),
            ProductProcessingAssets(assets_root),
        )
    # 「存储空间」产品处理分区的清扫器：只碰本地缓存文件，不碰业务数据。
    cache_sweep = ProductProcessingCacheSweep(service.assets, service.repository.database)
    dimension_service = getattr(service, "_dimension_canvas_service", None)
    owns_dimension_service = dimension_service is None
    if dimension_service is None:
        dimension_service = DimensionCanvasService(
            DimensionCanvasRepository(service.repository.database),
            service.repository,
            service.assets,
            DimensionRenderer(),
            source_loader=service.load_dimension_source,
            media_assets=service.media_assets,
        )
        setattr(service, "_dimension_canvas_service", dimension_service)
    @asynccontextmanager
    async def lifespan(_app):
        recover_task: asyncio.Task[None] | None = None

        def _recover() -> None:
            try:
                service.recover_background_work()
            except Exception:  # noqa: BLE001 - a single bad asset must not kill uvicorn
                logger.exception("recover_background_work failed; recovered work skipped")

        # 恢复任务在独立线程中 fire-and-forget 执行：
        # 1) recover_background_work 是同步阻塞的 DB/IO 作业（拉图/重试可能耗时数分钟），
        #    直接放在 lifespan 启动块里会阻塞事件循环，导致 uvicorn 迟迟打不出
        #    "Application startup complete."；
        # 2) 任何异常都被上面 try/except 吞掉，绝不冒泡到 lifespan 上下文，否则 FastAPI
        #    判定 "Application startup failed"，uvicorn 会以 SystemExit(3) 主动退出，
        #    launcher 观察到后反复拉起重启。
        try:
            recover_task = asyncio.create_task(asyncio.to_thread(_recover))
            yield
        finally:
            if recover_task is not None and not recover_task.done():
                recover_task.cancel()
            if owns_dimension_service:
                dimension_service.close()
            if owned_database is not None:
                owned_database.dispose()

    router = APIRouter(prefix="/product-processing", tags=["product_processing"], lifespan=lifespan if with_lifespan else None)
    router.include_router(create_dimension_canvas_router(dimension_service))

    @router.get("/engine/status")
    def engine_status() -> dict[str, Any]:
        return service.engine_status()

    @router.get("/ai-config")
    def ai_config() -> dict[str, Any]:
        from ..provider_config import ai_provider_summary

        return ai_provider_summary()

    @router.post("/ai/ping")
    def ai_ping() -> dict[str, Any]:
        from ..ai_client import AiClient, AiProviderError

        try:
            return AiClient().ping()
        except AiProviderError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    @router.get("/engine/prompts")
    def get_prompts() -> dict[str, Any]:
        return service.prompts()

    @router.post("/engine/prompts")
    def update_prompts(body: PromptUpdateRequest) -> dict[str, Any]:
        return _call(service.update_prompts, body.prompts)

    @router.post("/engine/prompts/reset")
    def reset_prompts() -> dict[str, Any]:
        return service.reset_prompts()

    @router.get("/engine/prompt-templates")
    def get_prompt_templates() -> dict[str, Any]:
        return service.prompt_templates()

    @router.post("/engine/prompt-templates")
    def save_prompt_template(body: PromptTemplateRequest) -> dict[str, Any]:
        return _call(service.save_prompt_template, body.model_dump())

    @router.post("/engine/prompt-templates/{template_id}/activate")
    def activate_prompt_template(template_id: int) -> dict[str, Any]:
        return _call(service.activate_prompt_template, template_id)

    @router.post("/engine/prompt-templates/deactivate")
    def deactivate_prompt_template() -> dict[str, Any]:
        return _call(service.deactivate_prompt_template)

    @router.post("/engine/prompt-templates/{template_id}/delete")
    def delete_prompt_template(template_id: int) -> dict[str, Any]:
        return _call(service.delete_prompt_template, template_id)

    @router.post("/engine/batch-image-prompt")
    def generate_batch_image_prompt(
        request: Request,
        body: BatchImagePromptRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """按本批次商品标题生成「本批次辅助提词」，供预设模板板块的生成按钮调用。

        该按钮在批次开始前触发，没有批次上下文；service 会先用此处的计费会话令牌
        申请一份批次级短期 Ark 密钥再直连豆包，生成后立即释放冻结。
        """
        return _call(
            service.generate_batch_image_prompt,
            body.model_dump(),
            workspace_id=_workspace(workspace_id),
            remote_token=_remote_token(request, customer_sessions),
        )

    @router.post("/engine/image-prompt-preview")
    def preview_image_prompt(body: ImagePromptPreviewRequest) -> dict[str, Any]:
        """五层卡片实时预览：纯 CPU 组装，不走 AI、不计费。"""

        return _call(service.preview_image_prompt, body.model_dump())

    @router.post("/demo-draft")
    async def create_demo_draft(
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if await request.body():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "local demo draft does not accept client fields")
        return service.demo_draft(_workspace(workspace_id))

    @router.get("/drafts")
    def list_drafts(
        status_filter: str | None = Query(default=None, alias="status"),
        source_type: Literal["web_manual_capture", "onebound_api"] | None = None,
        limit: int = Query(default=200, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        view: str = "full",
        selection_run_id: str | None = None,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.list_drafts(
            status_filter,
            limit,
            offset,
            summary=view.strip().lower() in {"summary", "compact", "list"},
            selection_run_id=selection_run_id,
            source_type=source_type,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/draft-batches")
    def list_draft_batches(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.list_draft_batches(
            limit=limit, offset=offset, workspace_id=_workspace(workspace_id)
        )

    @router.post("/draft-batches/{batch_id}/delete")
    def delete_draft_batch(
        batch_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.delete_draft_batch(
            batch_id=batch_id, workspace_id=_workspace(workspace_id)
        )

    @router.get("/drafts/revision")
    def drafts_revision(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, str]:
        return {"revision": service.drafts_revision(_workspace(workspace_id))}

    @router.post("/drafts")
    def create_draft(
        body: DraftCreateRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        payload = {**body.model_dump(exclude_none=True), **extras(body)}
        draft, created = _call(service.create_draft, payload, workspace_id=_workspace(workspace_id))
        return {"draft": draft, "created": created}

    # ---- 商品自定义组合：来源图暂存区（服务端持久化）----
    @router.get("/combo/sources")
    def list_combo_sources(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.list_combo_sources(_workspace(workspace_id))

    @router.post("/combo/sources")
    def add_combo_source(
        body: ComboSourceAddRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.add_combo_source,
            {**body.model_dump(exclude_none=True), **extras(body)},
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/combo/sources/upload")
    async def upload_combo_source(
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        form, file = await _upload_form(request, "image_file")
        try:
            return _call(
                service.add_combo_source,
                dict(form),
                image_content=await file.read(),
                image_filename=_filename(file, "combo-source.jpg"),
                image_content_type=str(getattr(file, "content_type", "") or ""),
                workspace_id=_workspace(workspace_id),
            )
        finally:
            await file.close()

    @router.delete("/combo/sources/{source_id}")
    def remove_combo_source(
        source_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(service.remove_combo_source, source_id, _workspace(workspace_id))

    @router.delete("/combo/sources")
    def clear_combo_sources(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.clear_combo_sources(_workspace(workspace_id))

    @router.get("/combo/sources/{source_id}/image")
    def combo_source_image(
        source_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> FileResponse:
        path = _call(
            service.combo_source_image_path,
            source_id,
            _workspace(workspace_id),
        )
        return FileResponse(path, filename=path.name)

    @router.post("/combo/generate-main")
    def generate_combo_main(
        request: Request,
        body: ComboProcessRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        # 组合生图直连：批次冻结领短期密钥，而不是服务端托管（server-managed-wuyin）。
        # 未登录时 freeze_batch_points 会给出可读报错；成功后按 four_grid 子项结算。
        return _call(
            service.run_combo_direct,
            _remote_token(request, customer_sessions),
            source_ref="product_processing:combo:generate-main",
            draft_id=body.draft_id,
            scope=list(COMBO_SCOPE_MAIN),
            workspace_id=_workspace(workspace_id),
            account_id=actor.id,
            run=lambda: service.generate_combo_main(
                body.draft_id,
                prompt=body.prompt or "",
                workspace_id=_workspace(workspace_id),
            ),
        )

    @router.post("/marketing/generate")
    def generate_marketing(
        request: Request,
        body: MarketingGenerateRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """精选处理独立生成：一个草稿一张营销图（照片层 + 本地排版合成）。

        计费走组合直连同款「冻结 → 短期密钥 → 结算」链路，scope 复用图片子项
        four_grid（每张营销图 = 1 次生图；专属定价项待服务端确认）。
        """
        return _call(
            service.run_combo_direct,
            _remote_token(request, customer_sessions),
            source_ref="product_processing:marketing:generate",
            draft_id=body.draft_id,
            scope=[MARKETING_BILLING_FEATURE],
            workspace_id=_workspace(workspace_id),
            account_id=actor.id,
            run=lambda: service.generate_marketing_image_api(
                body.draft_id,
                body.template,
                workspace_id=_workspace(workspace_id),
                mode=body.mode,
                style_template=body.marketing_style_template,
            ),
        )

    @router.post("/combo/process")
    def process_combo(
        request: Request,
        body: ComboProcessRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        # 组合处理直连：批次冻结领短期密钥（four_grid + detail_images），直连生成 3 张
        # 轮播 + 详情合成，成功后按 scope 结算。
        return _call(
            service.run_combo_direct,
            _remote_token(request, customer_sessions),
            source_ref="product_processing:combo:process",
            draft_id=body.draft_id,
            scope=list(COMBO_SCOPE_PROCESS),
            workspace_id=_workspace(workspace_id),
            account_id=actor.id,
            run=lambda: service.process_combo(
                body.draft_id,
                prompt=body.prompt or "",
                workspace_id=_workspace(workspace_id),
            ),
        )

    @router.post("/drafts/import")
    async def import_drafts(
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        form, file = await _upload_form(request, "file")
        try:
            content = await file.read()
            return _call(
                service.import_workbook,
                _filename(file, "products.xlsx"),
                content,
                str(form.get("source_type") or "excel"),
                int(form.get("max_products") or 0),
                _workspace(workspace_id),
            )
        finally:
            await file.close()

    @router.post("/intake/daily-selection")
    @router.post("/drafts/from-daily-selection")
    def intake_daily_selection(
        body: DailySelectionIntakeRequest,
        workspace_id: str | None = Header(default=None, alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if workspace_id and _workspace(workspace_id) != body.workspace_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "workspace_id does not match X-Workspace-ID")
        return _call(service.intake_daily_selection, body)

    @router.post("/intake/daily-selection/handoffs")
    def consume_daily_selection_handoffs(
        body: DailySelectionHandoffRequest,
        workspace_id: str | None = Header(default=None, alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if workspace_id:
            normalized = _workspace(workspace_id)
            if any(item.workspace_id != normalized for item in body.handoffs):
                raise HTTPException(status.HTTP_409_CONFLICT, "handoff workspace does not match X-Workspace-ID")
        return _call(service.consume_daily_selection_handoffs, body.handoffs)

    @router.get("/intake/daily-selection/{run_id}")
    def daily_selection_intake(
        run_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(service.daily_selection_intake, run_id, _workspace(workspace_id))

    @router.get("/source-images")
    def source_images(
        draft_id: int | None = None,
        task_id: int | None = None,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.source_images(draft_id, task_id, _workspace(workspace_id))

    @router.get("/drafts/{draft_id}")
    def draft_detail(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return {"draft": _call(service.get_draft, draft_id, _workspace(workspace_id))}

    @router.get("/drafts/{draft_id}/processed-preview")
    def draft_processed_preview(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """货源页「查看处理后详情」：某草稿最近一次 AI 处理结果（预检同款结构）。"""
        return _call(
            service.draft_processed_preview,
            draft_id,
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/drafts/{draft_id}/source-images/retry")
    def retry_source_images(
        draft_id: int,
        background_tasks: BackgroundTasks,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        workspace = _workspace(workspace_id)
        draft = _call(service.get_draft, draft_id, workspace)
        background_tasks.add_task(service.retry_draft_source_images, draft_id, workspace)
        return {"draft": draft, "sync": {"status": "scheduled"}}

    @router.patch("/drafts/{draft_id}")
    def update_draft(
        draft_id: int,
        body: DraftUpdateRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        payload = {**body.model_dump(exclude_unset=True), **extras(body)}
        return {"draft": _call(service.update_draft, draft_id, payload, workspace_id=_workspace(workspace_id))}

    @router.post("/drafts/{draft_id}/image")
    async def upload_draft_image(
        draft_id: int,
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        _form, file = await _upload_form(request, "image_file")
        try:
            draft = _call(
                service.save_draft_image,
                draft_id,
                await file.read(),
                _filename(file, "draft-image.jpg"),
                str(getattr(file, "content_type", "") or ""),
                _workspace(workspace_id),
            )
            return {"draft": draft}
        finally:
            await file.close()

    @router.get("/drafts/{draft_id}/image")
    def get_draft_image(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ):
        path = _call(service.draft_image_path, draft_id, _workspace(workspace_id))
        return FileResponse(path, filename=path.name)

    @router.get("/drafts/{draft_id}/media")
    def draft_media(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(service.draft_media, draft_id, workspace_id=_workspace(workspace_id))

    @router.get("/media-assets/{asset_id}/content", response_model=None)
    def media_asset_content(
        asset_id: str,
        workspace_id: str | None = Query(default=None),
        expires: int | None = Query(default=None, gt=0),
        signature: str | None = Query(default=None, min_length=32, max_length=128),
        w: int | None = Query(default=None, ge=64, le=1024),
        request_workspace: str | None = Header(default=None, alias="X-Workspace-ID"),
        authorization: str | None = Header(default=None),
    ) -> FileResponse:
        """取媒体资源原图。

        两条路：
        1. **带 expires + signature** —— `<img src>` 直连用（不能带 Authorization）。
           签名由每个资产自己的 access_token 派生，改不了也猜不出。
        2. **不带签名** —— 必须已登录（Bearer）。前端 httpBlob 走这条。

        为什么要有第 2 条：`preview_url()` 签出来的地址只活 ~2 小时。草稿库/发布页
        把地址存进表单，过几小时再读图必然 404 —— 文件明明还在，用户却只看到
        「请求的内容不存在或已被删除」，重传图也只能好两小时。
        """
        if expires is not None and signature is not None:
            workspace = _workspace(workspace_id)
            if request_workspace is not None and _workspace(request_workspace) != workspace:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "media asset not found")
            try:
                path, media_type = service.media_asset_content(
                    asset_id,
                    workspace_id=workspace,
                    expires=expires,
                    signature=signature,
                    width=w,
                )
            except (LookupError, OSError, ValueError):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "media asset not found") from None
        else:
            # 无签名：只认登录态。workspace 用地址里带的（资产是按 workspace 分目录的），
            # 没带才退回 token 里的工作区。
            actor = actor_from_authorization(authorization)
            workspace = _workspace(workspace_id or actor.workspace_id)
            try:
                path, media_type = service.media_asset_file(
                    asset_id,
                    workspace_id=workspace,
                    width=w,
                )
            except (LookupError, OSError, ValueError):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "media asset not found") from None
        return FileResponse(
            path,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/media-assets/{asset_id}/retry")
    def retry_media_asset(
        asset_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(service.retry_media_asset, asset_id, workspace_id=_workspace(workspace_id))

    @router.delete("/drafts/{draft_id}")
    def delete_draft(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        result = service.delete_drafts([draft_id], _workspace(workspace_id))
        if not result["ids"]:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "product draft not found")
        return {"draft_id": draft_id, "status": "deleted"}

    @router.delete("/drafts/{draft_id}/purge")
    def purge_draft(
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """物理删除草稿（不可恢复），用于释放数据库空间。"""
        result = service.purge_drafts([draft_id], _workspace(workspace_id))
        if not result["ids"]:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "product draft not found")
        return {"draft_id": draft_id, "status": "purged"}

    @router.post("/drafts/delete")
    def delete_drafts(
        body: DraftDeleteRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if not body.delete_all and not body.draft_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_ids is required")
        return service.delete_drafts(None if body.delete_all else body.draft_ids, _workspace(workspace_id))

    @router.post("/drafts/purge-sensitive")
    def purge_sensitive_drafts(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """按敏感词库一键剔除（软删，可撤回）标题命中的待处理草稿。"""
        return service.purge_sensitive_drafts(_workspace(workspace_id))

    @router.post("/drafts/direct-publish")
    def mark_drafts_direct_publish(
        body: DraftDirectPublishRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """草稿池「直接上架」：标记为直链采集，商品直接出现在成品库（不跑 AI 处理）。"""
        if not body.draft_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_ids is required")
        return service.mark_drafts_direct_link(body.draft_ids, workspace_id=_workspace(workspace_id))

    @router.post("/drafts/restore")
    def restore_drafts(
        body: DraftRestoreRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if not body.draft_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_ids is required")
        return service.restore_drafts(body.draft_ids, _workspace(workspace_id))

    @router.post("/drafts/sku-availability")
    def check_draft_sku_availability(
        body: DraftSkuAvailabilityRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        if not body.draft_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_ids is required")
        return _call(
            service.check_draft_sku_availability,
            body.draft_ids,
            workspace_id=_workspace(workspace_id),
            force=bool(body.force),
            skip_text_check=bool(body.skip_text_check),
            strict_sku_source=bool(body.strict_sku_source),
        )

    @router.get("/drafts/{draft_id}/variants/{variant_key}/export-preview")
    def sku_export_image_preview(
        draft_id: int,
        variant_key: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        workspace: str | None = Query(default=None, alias="workspace_id"),
        mode: str | None = Query(default=None),
        task_id: int | None = Query(default=None, gt=0),
    ) -> Response:
        """返回该 SKU 按导出规则处理后的图（避让中文裁剪 + 整条链接统一缩放）。

        预检页用它直接核对成品效果，不必先导出表格。``<img>`` 无法带自定义请求头，
        因此除 Header 外也接受同名查询参数；``mode`` 为预检页当前选择的策略
        （可能尚未保存），传给后端保证缩略图与页面选择一致。
        """
        content, media_type = _call(
            service.sku_export_image_preview,
            draft_id,
            variant_key,
            workspace_id=_workspace(workspace or workspace_id),
            mode=mode,
            task_id=task_id,
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=600"},
        )

    @router.post("/drafts/process")
    def process_drafts(
        request: Request,
        body: DraftProcessRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        payload = {**body.model_dump(), **extras(body)}
        _attach_billing_context_and_require_points(
            payload,
            actor,
            source_ref="product_processing:drafts/process",
            remote_token=_remote_token(request, customer_sessions),
            remote_customer_auth=remote_customer_auth,
        )
        return _call(
            service.process_drafts,
            payload,
            idempotency_key=request.headers.get("Idempotency-Key"),
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/engine/batch")
    @router.post("/engine/quick")
    @router.post("/import")
    async def process_workbook(
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        form, file = await _upload_form(request, "file")
        try:
            normalized = _normalize_form(form)
            remote_token = _remote_token(request, customer_sessions)
            available_points = _attach_billing_context_and_require_points(
                normalized,
                actor,
                source_ref="product_processing:workbook",
                remote_token=remote_token,
                remote_customer_auth=remote_customer_auth,
            )

            def final_billing_check(parsed_payload: dict[str, Any]) -> None:
                _attach_billing_context_and_require_points(
                    parsed_payload,
                    actor,
                    source_ref="product_processing:workbook",
                    remote_token=remote_token,
                    remote_customer_auth=remote_customer_auth,
                    available_points=available_points,
                )

            return _call(
                service.process_workbook,
                _filename(file, "products.xlsx"),
                await file.read(),
                normalized,
                idempotency_key=request.headers.get("Idempotency-Key"),
                workspace_id=_workspace(workspace_id),
                final_billing_check=final_billing_check,
            )
        finally:
            await file.close()

    @router.post("/engine/single")
    async def process_single(
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        form = await request.form()
        image = form.get("image_file")
        content = await image.read() if image is not None and hasattr(image, "read") else None
        try:
            normalized = _normalize_form(dict(form))
            billing_payload = {**normalized, "max_products": 1, "draft_ids": [1]}
            _attach_billing_context_and_require_points(
                billing_payload,
                actor,
                source_ref="product_processing:single",
                remote_token=_remote_token(request, customer_sessions),
                remote_customer_auth=remote_customer_auth,
            )
            if "_billing" in billing_payload:
                normalized["_billing"] = billing_payload["_billing"]
            return _call(
                service.process_single,
                normalized,
                image_content=content,
                image_filename=_filename(image, "product.jpg") if image else "",
                image_content_type=str(getattr(image, "content_type", "") or "") if image else "",
                idempotency_key=request.headers.get("Idempotency-Key"),
                workspace_id=_workspace(workspace_id),
            )
        finally:
            if image is not None and hasattr(image, "close"):
                await image.close()

    @router.get("/tasks/active-count")
    def task_active_count(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """返回仍在处理中的任务数，供前端「关闭页面提醒」判断。"""
        return {"count": service.active_task_count(_workspace(workspace_id))}

    @router.get("/tasks/history")
    def task_history(
        limit: int = Query(default=80, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        date_from: str | None = Query(default=None),
        date_to: str | None = Query(default=None),
        kind: Literal["processing", "marketing"] | None = Query(default=None),
        mode: Literal["single", "set"] | None = Query(default=None),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return service.task_history(
            limit,
            _workspace(workspace_id),
            offset=offset,
            date_from=date_from,
            date_to=date_to,
            marketing=None if kind is None else kind == "marketing",
            marketing_mode=mode,
        )

    @router.get("/tasks/{task_id}/outputs")
    def task_outputs(
        task_id: int,
        light: bool = Query(default=False),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.task_outputs,
            task_id,
            light=light,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/tasks/{task_id}/live")
    def task_live(
        task_id: int,
        draft_ids: str = Query(default=""),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """处理中实时快照：各链接阶段 + 已生成的图片（不像 preview 那样要求终态）。"""
        parsed = [
            int(chunk)
            for chunk in draft_ids.split(",")
            if chunk.strip().isdigit()
        ]
        return _call(
            service.task_live_snapshot,
            task_id,
            draft_ids=parsed,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/tasks/{task_id}/summary")
    def task_summary(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.task_outputs,
            task_id,
            summary_only=True,
            light=True,
            workspace_id=_workspace(workspace_id),
        )

    # ---- 预检环节（生成表格 → 预检 → 导出最终版 → 导入店小秘）----
    @router.get("/tasks/{task_id}/preview")
    def task_preview(
        task_id: int,
        media_limit: int | None = Query(default=None, ge=0),
        item_limit: int | None = Query(default=None, ge=0),
        item_offset: int = Query(default=0, ge=0),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.task_preview,
            task_id,
            workspace_id=_workspace(workspace_id),
            item_limit=item_limit,
            item_offset=item_offset,
            media_limit=media_limit,
        )

    @router.get("/tasks/{task_id}/preview/media")
    def task_preview_media(
        task_id: int,
        draft_ids: str = Query(default=""),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        ids = [
            int(value)
            for value in str(draft_ids or "").split(",")
            if str(value).strip().isdigit()
        ]
        return _call(
            service.task_preview_media,
            task_id,
            ids,
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/{draft_id}/listing-advice")
    def listing_advice(
        request: Request,
        task_id: int,
        draft_id: int,
        body: ListingAdviceRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        normalized_workspace = _workspace(workspace_id)
        snapshot = _task_billing_snapshot(service, task_id, normalized_workspace, actor)
        items = snapshot.get("items") if isinstance(snapshot, dict) else []
        if not any(
            isinstance(item, dict) and int(item.get("product_draft_id") or 0) == int(draft_id)
            for item in (items or [])
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "preview product not found")

        context = prepare_listing_context(body.title, body.description, body.category_path)
        if context.get("matched") is False:
            # 表里没有任何依据时不调 AI：既不必要地花一次积分，也避免让模型
            # 从三个不相关的候选里硬挑一条当结论。
            return deterministic_listing_advice(
                context,
                notice="未匹配到 996 表格中的任何规则，请人工确认类目；本次未消耗 AI 积分。",
            )

        token = _remote_token(request, customer_sessions)
        if remote_customer_auth is None or not token:
            return deterministic_listing_advice(
                context,
                notice="AI 会话暂不可用，当前为 996 表格规则建议。",
            )

        usage_id = ""
        try:
            reservation = remote_customer_auth.reserve_ai_usage(
                token,
                {
                    "feature_key": "product_processing.text",
                    "idempotency_key": f"listing-advice:{task_id}:{draft_id}:{body.request_id}",
                    "source_ref": f"product_processing:tasks/{task_id}/preview/{draft_id}/listing-advice",
                    "metadata": {
                        "task_id": task_id,
                        "item_id": draft_id,
                        "operation": "listing_advice",
                    },
                },
            )
            usage = reservation.get("usage") if isinstance(reservation, dict) else None
            if not isinstance(usage, dict):
                raise CustomerBillingProtocolError()
            usage_id = str(usage.get("usage_id") or "").strip()
            usage_status = str(usage.get("status") or "").strip()
            usage_feature = str(usage.get("feature_key") or "").strip()
            if not usage_id or usage_status != "reserved" or (
                usage_feature and usage_feature != "product_processing.text"
            ):
                raise CustomerBillingProtocolError()
        except (
            CustomerAuthRejected,
            CustomerAuthUnavailable,
            CustomerBillingPermissionError,
            CustomerBillingProtocolError,
        ):
            return deterministic_listing_advice(
                context,
                notice="AI 积分服务暂不可用，当前为 996 表格规则建议。",
            )

        try:
            with server_ai_context(token, {"text": usage_id}):
                content = DoubaoArkClient("text").complete(build_listing_advice_messages(context))
            advice = merge_ai_listing_advice(context, content)
        except (DoubaoArkError, ValueError, TypeError):
            try:
                remote_customer_auth.settle_ai_usage_failure(
                    token,
                    usage_id,
                    {"error_message": "listing advice generation failed"},
                )
            except (
                CustomerAuthRejected,
                CustomerAuthUnavailable,
                CustomerBillingPermissionError,
                CustomerBillingProtocolError,
            ):
                pass
            return deterministic_listing_advice(
                context,
                notice="AI 暂未生成成功，已返回 996 表格规则建议，未扣本次 AI 积分。",
            )

        try:
            remote_customer_auth.settle_ai_usage_success(
                token,
                usage_id,
                {
                    "metadata": {
                        "task_id": task_id,
                        "item_id": draft_id,
                        "matched_rule_number": advice["matched_rule_number"],
                    }
                },
            )
        except (
            CustomerAuthRejected,
            CustomerAuthUnavailable,
            CustomerBillingPermissionError,
            CustomerBillingProtocolError,
        ):
            advice["notice"] = "建议已生成，积分结算状态将在服务恢复后同步。"
        return advice

    @router.patch("/tasks/{task_id}/preview")
    def save_preview(
        task_id: int,
        body: PreviewSaveRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.save_task_preview,
            task_id,
            [item.model_dump(exclude_unset=True) for item in body.items],
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/{draft_id}/exclude")
    def exclude_preview_item(
        task_id: int,
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.set_preview_item_excluded,
            task_id,
            int(draft_id),
            excluded=True,
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/{draft_id}/restore")
    def restore_preview_item(
        task_id: int,
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.set_preview_item_excluded,
            task_id,
            int(draft_id),
            excluded=False,
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/exclude")
    def exclude_preview_items(
        task_id: int,
        body: PreviewExcludeRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        # 批量排除/恢复：一次写入任务设置并返回轻量结果，避免逐条重建整份预检导致的请求超时。
        return _call(
            service.set_preview_items_excluded,
            task_id,
            body.draft_ids,
            excluded=body.excluded,
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/{draft_id}/regenerate-detail")
    def regenerate_preview_detail(
        task_id: int,
        draft_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.regenerate_preview_detail_images,
            task_id,
            int(draft_id),
            workspace_id=_workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/preview/items/{draft_id}/regenerate-images")
    def start_preview_image_regen(
        task_id: int,
        draft_id: int,
        body: PreviewImageRegenRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        # 重做 AI 底图比较慢（单张 60-90s）：立即返回 job_id，前端轮询进度。
        return _call(
            service.start_preview_image_regen,
            task_id,
            int(draft_id),
            [item.model_dump() for item in body.items],
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/tasks/{task_id}/preview/items/{draft_id}/regen-jobs/{job_id}")
    def preview_image_regen_job(
        task_id: int,
        draft_id: int,
        job_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.preview_image_regen_job,
            task_id,
            int(draft_id),
            job_id,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/preview/assets/{asset_id}/content", response_model=None)
    def preview_asset_content(
        asset_id: str,
        workspace_id: str = Query(...),
        expires: int | None = Query(default=None, gt=0),
        signature: str | None = Query(default=None, min_length=32, max_length=128),
        request_workspace: str | None = Header(default=None, alias="X-Workspace-ID"),
        authorization: str | None = Header(default=None),
    ) -> FileResponse:
        workspace = _workspace(workspace_id)
        if request_workspace is not None and _workspace(request_workspace) != workspace:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "preview image asset not found")
        try:
            if expires is not None and signature is not None:
                path, media_type = service.preview_images.preview_asset_content(
                    asset_id,
                    workspace_id=workspace,
                    expires=expires,
                    signature=signature,
                )
            else:
                # 签名地址只活 ~2 小时，表单存下的地址过期后再读必然 404。
                # 不带签名就只认登录态（和 media-assets 同款第 2 条路），
                # 前端 httpBlob 剥掉过期签名后走这条。
                actor_from_authorization(authorization)
                path, media_type = service.preview_images.preview_asset_file(
                    asset_id,
                    workspace_id=workspace,
                )
        except (LookupError, OSError, ValueError):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "preview image asset not found",
            ) from None
        return FileResponse(
            path,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/tasks/{task_id}/preview/assets")
    async def upload_preview_assets(
        task_id: int,
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        form = await request.form()
        try:
            draft_id = int(str(form.get("draft_id") or 0) or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "draft_id is required") from exc
        files = [value for value in form.getlist("image_files") if hasattr(value, "read")]
        if draft_id <= 0 or not files:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "draft_id and image_files are required",
            )
        if len(files) > 20:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "at most 20 images may be uploaded")
        assets: list[dict[str, Any]] = []
        try:
            for upload in files:
                assets.append(
                    _call(
                        service.register_preview_upload,
                        task_id,
                        draft_id,
                        await _read_limited_upload(upload),
                        _filename(upload, "preview-image.jpg"),
                        str(getattr(upload, "content_type", "") or ""),
                        workspace_id=_workspace(workspace_id),
                    )
                )
        finally:
            for upload in files:
                await upload.close()
        return {"assets": assets}

    @router.post("/tasks/{task_id}/preview/assets/import-url")
    def import_preview_asset_from_url(
        task_id: int,
        body: PreviewAssetImportRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return {
            "asset": _call(
                service.import_preview_image_from_url,
                task_id,
                int(body.draft_id),
                body.url,
                workspace_id=_workspace(workspace_id),
            )
        }

    @router.get("/tasks/{task_id}/preview/sku-text-review")
    def sku_text_review_status(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.sku_text_review_status,
            task_id,
            workspace_id=_workspace(workspace_id),
        )

    @router.post(
        "/tasks/{task_id}/preview/finalize",
        status_code=status.HTTP_202_ACCEPTED,
    )
    def finalize_preview(
        task_id: int,
        body: PreviewFinalizeRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        idempotency_key: str = Header(default="", alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        return _call(
            service.begin_preview_finalize,
            task_id,
            [item.model_dump(exclude_unset=True) for item in body.items],
            workspace_id=_workspace(workspace_id),
            idempotency_key=str(idempotency_key or "").strip(),
            export_format=body.export_format,
        )

    @router.get("/tasks/{task_id}/preview/finalize-runs")
    def list_preview_finalize_runs(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        limit: int = 10,
    ) -> dict[str, Any]:
        """该任务的历史导出记录。

        导出的表格是服务端落盘的，记录一直在库里；前端原先只把 run id 存在页面会话里，
        关掉页面就再也找不到之前生成的表格，只能反复点「完成预审并导出」并撞幂等冲突。
        """
        return {
            "runs": _call(
                service.list_preview_finalize_runs,
                task_id,
                workspace_id=_workspace(workspace_id),
                limit=limit,
            )
        }

    @router.get("/tasks/{task_id}/preview/finalize/{run_id}")
    def preview_finalize_status(
        task_id: int,
        run_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.preview_finalize_status,
            task_id,
            run_id,
            workspace_id=_workspace(workspace_id),
        )

    @router.post(
        "/tasks/{task_id}/preview/finalize/{run_id}/retry",
        status_code=status.HTTP_202_ACCEPTED,
    )
    def retry_preview_finalize(
        task_id: int,
        run_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.retry_preview_finalize,
            task_id,
            run_id,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/tasks/{task_id}/preview/finalize/{run_id}/download")
    def download_preview_finalize(
        task_id: int,
        run_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ):
        path = _call(
            service.preview_finalize_download_path,
            task_id,
            run_id,
            workspace_id=_workspace(workspace_id),
        )
        return FileResponse(path, filename=path.name, media_type=_download_media_type(path))

    @router.post("/tasks/{task_id}/preview/finalize/{run_id}/export-miaoshou")
    def export_miaoshou_preview(
        task_id: int,
        run_id: str,
        body: MiaoshouExportRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(
            service.export_miaoshou_workbook,
            task_id,
            run_id,
            body.kind,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/tasks/{task_id}/preview/finalize/{run_id}/miaoshou-download")
    def download_miaoshou_preview(
        task_id: int,
        run_id: str,
        kind: str = Query(default="", max_length=16),
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ):
        path = _call(
            service.miaoshou_download_path,
            task_id,
            run_id,
            kind,
            workspace_id=_workspace(workspace_id),
        )
        return FileResponse(path, filename=path.name, media_type=_download_media_type(path))

    @router.post("/tasks/{task_id}/pause")
    def pause_task(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        return _call(service.pause_task, task_id, _workspace(workspace_id))

    @router.post("/tasks/{task_id}/leave")
    def leave_task(
        task_id: int,
        workspace: str = Query(default="local"),
    ) -> dict[str, Any]:
        """页面关闭信标（pagehide 时 sendBeacon 触发）：只标记「这个页面不再看这个任务」。

        参数走 query 是因为 sendBeacon 带不了自定义头。这里**不会立刻停任务**：维护循环
        在宽限期之后才暂停，且宽限期内任何一次轮询（刷新/重开/另一个页签还在看）都会撤销。
        信标是尽力而为的——丢了最多是任务继续跑，不会误停。
        """
        service.mark_task_left(task_id, _workspace(workspace))
        return {"ok": True}

    @router.post("/tasks/{task_id}/cancel")
    def cancel_task(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """取消任务：终态操作，未处理链接立即标记失败并释放（不再产生 AI 费用）。"""
        return _call(service.cancel_task, task_id, _workspace(workspace_id))

    @router.post("/tasks/{task_id}/finalize-successes")
    def finalize_paused_successes(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        """永久取消暂停任务的剩余商品，并只保留成功商品进入预检。"""
        return _call(
            service.finalize_paused_successes,
            task_id,
            _workspace(workspace_id),
        )

    @router.post("/tasks/{task_id}/resume")
    def resume_task(
        request: Request,
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        normalized_workspace = _workspace(workspace_id)
        snapshot = _task_billing_snapshot(service, task_id, normalized_workspace, actor)
        token = _remote_token(request, customer_sessions)
        task_projection = snapshot.get("task") if isinstance(snapshot, dict) else {}
        metadata = task_projection.get("metadata") if isinstance(task_projection, dict) else {}
        settings = metadata.get("settings") if isinstance(metadata, dict) else {}
        billing_summary = _reconcile_billing_before_precheck(
            service,
            task_id,
            settings if isinstance(settings, dict) else {},
            token,
            remote_customer_auth,
        )
        pending_ids = [
            int(item["product_draft_id"])
            for item in snapshot.get("items", [])
            if isinstance(item, dict)
            and item.get("status") in {"pending", "running"}
            and item.get("product_draft_id")
        ]
        billing_payload = {
            **(settings if isinstance(settings, dict) else {}),
            "draft_ids": pending_ids,
            "preflight_only": bool(metadata.get("preflight_only")) if isinstance(metadata, dict) else False,
        }
        if pending_ids:
            _attach_billing_context_and_require_points(
                billing_payload,
                actor,
                source_ref=f"product_processing:tasks/{task_id}/resume",
                remote_token=token,
                remote_customer_auth=remote_customer_auth,
                available_points=billing_summary["available_points"],
                pricing=billing_summary["pricing"],
            )
        return _call(
            service.resume_task,
            task_id,
            normalized_workspace,
            remote_token=token,
        )

    @router.post("/tasks/{task_id}/retry-attention")
    def retry_attention(
        request: Request,
        task_id: int,
        body: RetryTaskRequest | None = None,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        normalized_workspace = _workspace(workspace_id)
        snapshot = _task_billing_snapshot(service, task_id, normalized_workspace, actor)
        items = snapshot.get("items") if isinstance(snapshot, dict) else []
        requested_ids = set(body.draft_ids or []) if body else set()
        retry_draft_ids = [
            int(item["product_draft_id"])
            for item in items or []
            if isinstance(item, dict)
            and item.get("status") in {"failed", "attention_required"}
            and (not requested_ids or int(item.get("product_draft_id") or 0) in requested_ids)
        ]
        token = _remote_token(request, customer_sessions)
        task_projection = snapshot.get("task") if isinstance(snapshot, dict) else {}
        metadata = task_projection.get("metadata") if isinstance(task_projection, dict) else {}
        settings = metadata.get("settings") if isinstance(metadata, dict) else {}
        billing_summary = _reconcile_billing_before_precheck(
            service,
            task_id,
            settings if isinstance(settings, dict) else {},
            token,
            remote_customer_auth,
        )
        if retry_draft_ids:
            billing_payload = {
                **(settings if isinstance(settings, dict) else {}),
                "draft_ids": retry_draft_ids,
                "preflight_only": bool(metadata.get("preflight_only")) if isinstance(metadata, dict) else False,
            }
            _attach_billing_context_and_require_points(
                billing_payload,
                actor,
                source_ref=f"product_processing:tasks/{task_id}/retry-attention",
                remote_token=token,
                remote_customer_auth=remote_customer_auth,
                available_points=billing_summary["available_points"],
                pricing=billing_summary["pricing"],
            )
        return _call(
            service.retry_attention,
            task_id,
            normalized_workspace,
            draft_ids=body.draft_ids if body else None,
            remote_token=token,
        )

    @router.post("/tasks/{task_id}/identity-confirm")
    def confirm_identity_sellable(
        request: Request,
        task_id: int,
        body: RetryTaskRequest | None = None,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        normalized_workspace = _workspace(workspace_id)
        snapshot = _task_billing_snapshot(service, task_id, normalized_workspace, actor)
        items = snapshot.get("items") if isinstance(snapshot, dict) else []
        requested_ids = set(body.draft_ids or []) if body else set()
        confirm_draft_ids = [
            int(item["product_draft_id"])
            for item in items or []
            if isinstance(item, dict)
            and item.get("status") in {"failed", "attention_required"}
            and isinstance(item.get("result"), dict)
            and item["result"].get("error_type") == "vision_subject_low_confidence"
            and (not requested_ids or int(item.get("product_draft_id") or 0) in requested_ids)
        ]
        token = _remote_token(request, customer_sessions)
        task_projection = snapshot.get("task") if isinstance(snapshot, dict) else {}
        metadata = task_projection.get("metadata") if isinstance(task_projection, dict) else {}
        settings = metadata.get("settings") if isinstance(metadata, dict) else {}
        billing_summary = _reconcile_billing_before_precheck(
            service,
            task_id,
            settings if isinstance(settings, dict) else {},
            token,
            remote_customer_auth,
        )
        if confirm_draft_ids:
            billing_payload = {
                **(settings if isinstance(settings, dict) else {}),
                "draft_ids": confirm_draft_ids,
                "preflight_only": bool(metadata.get("preflight_only")) if isinstance(metadata, dict) else False,
            }
            _attach_billing_context_and_require_points(
                billing_payload,
                actor,
                source_ref=f"product_processing:tasks/{task_id}/identity-confirm",
                remote_token=token,
                remote_customer_auth=remote_customer_auth,
                available_points=billing_summary["available_points"],
                pricing=billing_summary["pricing"],
            )
        return _call(
            service.confirm_identity_sellable,
            task_id,
            normalized_workspace,
            draft_ids=body.draft_ids if body else None,
            remote_token=token,
        )

    @router.post("/tasks/{task_id}/clear")
    def clear_task(
        task_id: int,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        normalized_workspace = _workspace(workspace_id)
        _task_billing_snapshot(service, task_id, normalized_workspace, actor)
        return _call(service.clear_task, task_id, normalized_workspace)

    @router.get("/tasks/{task_id}/download")
    def download(
        task_id: int,
        kind: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ):
        path = _call(service.download_path, task_id, kind, _workspace(workspace_id))
        return FileResponse(path, filename=path.name, media_type=_download_media_type(path))

    @router.post("/tasks/{task_id}/download-form")
    async def download_form(
        task_id: int,
        request: Request,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ):
        form = await request.form()
        path = _call(
            service.download_path,
            task_id,
            str(form.get("kind") or ""),
            _workspace(workspace_id),
        )
        return FileResponse(path, filename=path.name, media_type=_download_media_type(path))

    @router.get("/cache/sweep/scan")
    def scan_cache_sweep(
        older_than_hours: int = Query(default=48, ge=1, le=24 * 30),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        # 「存储空间」扫描（只读）：按可勾选分类返回可释放的文件数 / 字节数，
        # 不删任何东西；分类语义与引用护栏见 cache_sweep.py 模块文档。
        return cache_sweep.preview_local_cache(older_than_hours=older_than_hours)

    @router.post("/cache/sweep")
    def sweep_cache(
        older_than_hours: int = Query(default=48, ge=1, le=24 * 30),
        categories: str | None = Query(
            default=None, description="逗号分隔的清扫分类键；省略 = 全部"
        ),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        # 手动缓存清扫（产品处理侧）：与「存储空间」勾选联动，只清勾选的分类；
        # 引用护栏与两个「显式勾选才清」的例外分类（复核原图 / 导出表格）见
        # cache_sweep.py 模块文档。
        selected = None
        if categories is not None:
            selected = [item.strip() for item in categories.split(",") if item.strip()]
        return _call(
            cache_sweep.sweep_local_cache,
            older_than_hours=older_than_hours,
            categories=selected,
        )

    # ---- 自定义背景底板：用户上传实拍背景，主图出图后按像素合成 ----
    @router.get("/backgrounds")
    def list_backgrounds(
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        items = service.custom_backgrounds.list(workspace_id=_workspace(workspace_id))
        return {"items": items}

    @router.post("/backgrounds")
    def upload_background(
        body: BackgroundUploadRequest,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        # JSON base64 上传：避免为背景图单独引入 multipart 解析路径。
        return _call(
            service.custom_backgrounds.save,
            body.data,
            name=body.name,
            workspace_id=_workspace(workspace_id),
        )

    @router.get("/backgrounds/{background_id}/file", response_model=None)
    def background_file(
        background_id: str,
        variant: str = Query(default="main"),
        workspace_id: str | None = Header(default=None, alias="X-Workspace-ID"),
        workspace: str = Query(default="", alias="workspace"),
    ) -> FileResponse:
        # <img> 带不了自定义请求头，所以同时接受 ?workspace= 兜底（与尺寸画布预览一致）。
        try:
            path = service.custom_backgrounds.file_path(
                background_id,
                workspace_id=_workspace(workspace_id or workspace or "local"),
                thumb=str(variant or "").strip().lower() == "thumb",
            )
        except FileNotFoundError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "背景图不存在") from None
        return FileResponse(
            path,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/backgrounds/{background_id}")
    def delete_background(
        background_id: str,
        workspace_id: str = Header(default="local", alias="X-Workspace-ID"),
    ) -> dict[str, Any]:
        try:
            service.custom_backgrounds.delete(
                background_id, workspace_id=_workspace(workspace_id)
            )
        except FileNotFoundError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "背景图不存在") from None
        return {"id": background_id, "status": "deleted"}

    return router


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except ProductProcessingNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ProductProcessingConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ProductProcessingValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except CustomerBillingProtocolError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "remote billing service returned an invalid response",
        ) from exc
    except CustomerAuthUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "remote billing service is unavailable",
        ) from exc
    except CustomerAuthRejected as exc:
        remote_status = getattr(exc, "status_code", None)
        if type(remote_status) is int and 400 <= remote_status < 500:
            raise HTTPException(remote_status, "remote billing request was rejected") from exc
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "remote billing service returned an invalid error status",
        ) from exc
    except CustomerBillingPermissionError as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "remote billing session was rejected",
        ) from exc
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def _task_billing_snapshot(
    service: ProductProcessingService,
    task_id: int,
    workspace_id: str,
    actor: Actor,
) -> dict[str, Any]:
    snapshot = _call(service.task_outputs, task_id, workspace_id=workspace_id)
    task_projection = snapshot.get("task") if isinstance(snapshot, dict) else {}
    metadata = task_projection.get("metadata") if isinstance(task_projection, dict) else {}
    settings = metadata.get("settings") if isinstance(metadata, dict) else {}
    billing = settings.get("_billing") if isinstance(settings, dict) else {}
    account_id = str(billing.get("account_id") or "").strip() if isinstance(billing, dict) else ""
    if account_id and account_id != actor.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product processing task not found")
    return snapshot


def _attach_billing_context_and_require_points(
    payload: dict[str, Any],
    actor: Actor,
    *,
    source_ref: str,
    remote_token: str,
    remote_customer_auth: CustomerAuthClient | None,
    available_points: int | float | None = None,
    pricing: dict[str, Any] | None = None,
) -> None:
    if bool(payload.get("preflight_only")) or bool(payload.get("category_preflight_only")):
        return
    if remote_customer_auth is None or not remote_token:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "server billing session is unavailable",
        )
    summary = (
        {"available_points": available_points, "pricing": pricing}
        if available_points is not None and isinstance(pricing, dict)
        else _remote_billing_summary(remote_customer_auth, remote_token)
    )
    pricing = summary["pricing"]
    quantity = _billing_quantity(payload)
    # 商品自定义组合按整条流程一口价分两步预扣（combo_points 覆盖默认按项计费）。
    combo_points = payload.get("combo_points")
    if combo_points is not None:
        try:
            estimated_points = max(0.0, float(combo_points))
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "combo_points 必须是数值") from None
    else:
        estimated_points = quantity * _billing_points_per_item(payload, pricing)
    if estimated_points <= 0:
        return
    available = available_points if available_points is not None else summary["available_points"]
    if available < estimated_points:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"积分不足：本次预计需要 {estimated_points} 积分，当前可用 {available} 积分。",
        )
    payload["_billing"] = {
        "account_id": actor.id,
        "username": actor.username,
        "role": actor.role,
        "workspace_id": actor.workspace_id,
        "workspace_code": actor.workspace_code,
        "source_ref": source_ref,
        "remote_token": remote_token,
        "estimated_points": estimated_points,
        "pricing_version": pricing["rule_version"],
        "pricing_rule": pricing,
    }
    return available


def _reconcile_billing_before_precheck(
    service: ProductProcessingService,
    task_id: int,
    settings: dict[str, Any],
    remote_token: str,
    remote_customer_auth: CustomerAuthClient | None,
) -> dict[str, Any]:
    billing = settings.get("_billing") if isinstance(settings.get("_billing"), dict) else {}
    if not str(billing.get("account_id") or "").strip():
        return {"available_points": None, "pricing": None}
    if remote_customer_auth is None or not remote_token:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "server billing session is unavailable",
        )
    summary = _remote_billing_summary(remote_customer_auth, remote_token)
    if service.repository.product_billing_attempts(task_id=task_id, pending_only=True):
        _call(service.reconcile_product_billing, task_id, remote_token)
        summary = _remote_billing_summary(remote_customer_auth, remote_token)
    return summary


def _remote_available_points(
    remote_customer_auth: CustomerAuthClient,
    remote_token: str,
) -> int | float:
    return _remote_billing_summary(remote_customer_auth, remote_token)["available_points"]


def _remote_billing_summary(
    remote_customer_auth: CustomerAuthClient,
    remote_token: str,
) -> dict[str, Any]:
    try:
        summary = remote_customer_auth.billing_summary(remote_token)
    except CustomerBillingProtocolError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "remote billing service returned an invalid response",
        ) from exc
    except CustomerAuthUnavailable as exc:
        print(f"[billing-diag] CustomerAuthUnavailable: {exc}", flush=True)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "remote billing service is unavailable",
        ) from exc
    except CustomerAuthRejected as exc:
        remote_status = getattr(exc, "status_code", None)
        if type(remote_status) is int and 400 <= remote_status < 500:
            raise HTTPException(remote_status, "remote billing request was rejected") from exc
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "remote billing service returned an invalid error status",
        ) from exc
    except CustomerBillingPermissionError as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "remote billing session was rejected",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "remote billing service returned an invalid response",
        ) from exc

    if not isinstance(summary, dict):
        _raise_invalid_remote_wallet_summary()
    wallet = summary.get("wallet")
    pricing = summary.get("pricing")
    if not isinstance(wallet, dict) or "available_points" not in wallet:
        _raise_invalid_remote_wallet_summary()
    versioned_pricing = (
        isinstance(pricing, dict)
        and isinstance(pricing.get("features"), dict)
        and str(pricing.get("rule_version") or "").strip() != ""
        and str(pricing.get("point_unit_scale") or "").strip().isdigit()
        and int(pricing["point_unit_scale"]) == 10
    )
    if not versioned_pricing:
        # 兼容旧版计费服务：pricing 缺失或仍为 draft/point_ratio 旧结构时，降级为固定费率。
        pricing = _legacy_billing_pricing()
    raw_available = wallet.get("available_points")
    if type(raw_available) is int:
        available: int | float = raw_available
    elif type(raw_available) is float and versioned_pricing:
        available = raw_available
    if isinstance(raw_available, str):
        normalized = raw_available.strip()
        try:
            available = float(normalized)
        except ValueError:
            _raise_invalid_remote_wallet_summary()
    if "available" not in locals():
        _raise_invalid_remote_wallet_summary()
    try:
        scale = int(pricing.get("point_unit_scale"))
        features = pricing.get("features")
    except (TypeError, ValueError):
        _raise_invalid_remote_wallet_summary()
    if not str(pricing.get("rule_version") or "").strip() or scale != 10 or not isinstance(features, dict):
        _raise_invalid_remote_wallet_summary()
    return {"available_points": available, "pricing": pricing}


def _legacy_billing_pricing() -> dict[str, Any]:
    """Support older account services during the server-rules rollout.

    New account services always return `pricing`; legacy services do not.  The
    fallback mirrors the previous fixed reservation values and is deliberately
    used only when the server did not advertise a versioned rule.
    """
    return {
        "rule_version": "legacy-link-40-v2",
        "point_unit_scale": 10,
        "features": {
            "product_processing.text": {"reserve_points": 5},
            "product_processing.image_grid_2k": {"reserve_points": 40},
            "product_processing.vision": {"reserve_points": 15},
        },
    }


def _raise_invalid_remote_wallet_summary() -> NoReturn:
    raise HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        "remote billing service returned an invalid wallet summary",
    )


def _remote_token(request: Request, sessions: LocalSessionService | None) -> str:
    if sessions is None:
        return ""
    authorization = request.headers.get("authorization") or ""
    token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    session = sessions.store.get_session(token) if token else None
    return str(session.remote_token or "") if session is not None else ""


def _billing_points_per_item(payload: dict[str, Any], pricing: dict[str, Any]) -> float:
    scope = set(payload.get("processing_scope") or [])
    marketing_flag = payload.get("marketing_images")
    if isinstance(marketing_flag, str):
        marketing_flag = marketing_flag.strip().lower() in {"1", "true", "yes", "on"}
    if "marketing_images" in scope or bool(marketing_flag):
        # 精选处理一口价 40/商品（marketing_images 专属定价项，待服务端确认）；
        # 不再按文字/生图/视觉子项累加预估。
        return float(MARKETING_LINK_POINTS)
    text_enabled = (
        "title" in scope
        or "details" in scope
        or "product_dimensions" in scope
        or bool(payload.get("title_optimize", True))
        or bool(payload.get("description", True))
        or bool(payload.get("size", True))
    )
    image_enabled = (
        "four_grid" in scope
        or "detail_images" in scope
        or bool(payload.get("grid_image", True))
        or bool(payload.get("image_rewrite", True))
        or bool(payload.get("detail_image", True))
    )
    features = pricing.get("features") if isinstance(pricing.get("features"), dict) else {}
    try:
        text_points = float(features["product_processing.text"]["reserve_points"])
        image_points = float(features["product_processing.image_grid_2k"]["reserve_points"])
    except (KeyError, TypeError, ValueError):
        _raise_invalid_remote_wallet_summary()
    # 新计费口径：单条链接 = 文本 5 + 主图 20（冻结上限 30），不再叠加 vision。
    total = (text_points if text_enabled else 0.0) + (image_points if image_enabled else 0.0)
    return total


def _billing_quantity(payload: dict[str, Any]) -> int:
    raw_ids = payload.get("draft_ids")
    if isinstance(raw_ids, list):
        count = len(
            {
                int(item)
                for item in raw_ids
                if str(item).strip().isdigit() and int(item) > 0
            }
        )
    else:
        count = 0
    try:
        max_count = int(payload.get("max_products") or 0)
    except (TypeError, ValueError):
        max_count = 0
    if count and max_count > 0:
        return min(count, max_count)
    if count:
        return count
    return max(1, max_count)


async def _upload_form(request: Request, field: str):
    form_data = await request.form()
    file = form_data.get(field)
    if file is None or not hasattr(file, "read"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{field} is required")
    return dict(form_data), file


async def _read_limited_upload(file: Any, limit: int = 25 * 1024 * 1024) -> bytes:
    """Read at most the preview image contract plus one byte, never unbounded."""
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "preview image exceeds 25 MiB")
    return bytes(content)


def _filename(file: Any, fallback: str) -> str:
    return str(getattr(file, "filename", "") or fallback)


def _normalize_form(form: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    bool_fields = {
        "async_mode",
        "skip_duplicates",
        "ip_check",
        "title_optimize",
        "description",
        "size",
        "grid_image",
        "detail_image",
        "product_video_template",
        "cos_upload",
        "strict_external",
        "qualification_mode",
        "ai_media_opt_in",
        "image_rewrite",
        "preserve_source_images",
        "source_image_to_library",
        "preflight_only",
        "include_product_video",
    }
    int_fields = {"max_products", "plugin_session_id"}
    for key, value in form.items():
        if hasattr(value, "read"):
            continue
        if key in bool_fields:
            normalized[key] = str(value).strip().lower() in {"1", "true", "yes", "on", "strict"}
        elif key in int_fields:
            try:
                normalized[key] = int(value or 0)
            except (TypeError, ValueError):
                normalized[key] = 0
        else:
            normalized[key] = value
    return normalized


def _download_media_type(path: Path) -> str:
    if path.suffix.lower() == ".xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return "text/csv; charset=utf-8"


def _workspace(value: str | None) -> str:
    normalized = str(value or "local").strip()
    if not normalized:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "workspace id must not be empty")
    return normalized
