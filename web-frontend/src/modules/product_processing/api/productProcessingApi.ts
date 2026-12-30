import { apiRequest } from "../../../shared/api/apiClient";
import { ppRequest, ppUpload, type ApiContext } from "./client";
import { productProcessingApiContext } from "./context";
import type {
  DraftMediaResponse,
  DraftSkuAvailabilityResponse,
  MediaAssetView,
  MiaoshouExportResponse,
  MiaoshouTemplateKind,
  PreviewCoreFields,
  PreviewExportFormat,
  PreviewFinalizeRun,
  PreviewImageAsset,
  PreviewImageManifest,
  PreviewMediaResponse,
  PreviewResponse,
  ShippingPackageRecordOverride,
} from "../types";

export type DraftSourceType = "web_manual_capture" | "onebound_api";

export type PrimarySourceImage = {
  sync_status: "pending" | "syncing" | "ready" | "failed";
  sync_error: string;
};

export type ProductDraft = {
  id: number;
  source_type: DraftSourceType;
  source_ref: string;
  title: string;
  image_url: string;
  image_path: string;
  primary_source_image: PrimarySourceImage | null;
  raw_payload: {
    source_platform?: string;
    collection_mode?: string;
  };
};

export async function listProductDrafts(sourceType?: DraftSourceType): Promise<ProductDraft[]> {
  const query = sourceType ? `?source_type=${encodeURIComponent(sourceType)}` : "";
  // 必须带 workspace 头：不带时后端落到 "local" 空间，永远查不到本工作区的草稿
  // （2026-11-23 精选处理页空白的根因）。
  const ctx = productProcessingApiContext();
  return (
    await apiRequest<{ drafts: ProductDraft[] }>(`/product-processing/drafts${query}`, {
      headers: { "X-Workspace-ID": ctx.workspaceId },
    })
  ).drafts;
}

export type DraftCollectionBatch = {
  batch_id: string;
  source_type: string;
  collection_channel: string;
  platform: string;
  channel_name?: string;
  count: number;
  first_created_at: string;
  latest_updated_at: string;
};

export async function listDraftBatches(limit = 100, offset = 0): Promise<{ batches: DraftCollectionBatch[]; pagination: { has_more: boolean } }> {
  return apiRequest(`/product-processing/draft-batches?limit=${limit}&offset=${offset}`);
}

export async function deleteDraftBatch(batchId: string): Promise<{ deleted_count: number }> {
  return apiRequest(`/product-processing/draft-batches/${encodeURIComponent(batchId)}/delete`, {
    method: "POST",
  });
}

export function retryProductDraftSourceImages(draftId: number): Promise<{ sync: { status: string } }> {
  return apiRequest(`/product-processing/drafts/${encodeURIComponent(String(draftId))}/source-images/retry`, {
    method: "POST",
  });
}

export type PreviewSavePayload = {
  product_draft_id: number;
  expected_preview_revision: number;
  expected_result_version: string;
  overrides: {
    title: string;
    description: string;
    core_fields: PreviewCoreFields;
    image_manifest_v2: PreviewImageManifest;
    shipping_package_records?: Record<string, ShippingPackageRecordOverride>;
    variant_image_mode?: "source" | "main" | "auto" | "ai";
    /** 被整行剔除的 SKU 变种键：导出时该变种不产生表格行。 */
    excluded_variant_keys?: string[];
    /** 逐个 SKU 指定的规格图：键=变种键，值=预览资产 ID 或 http(s) 图片地址。 */
    variant_image_overrides?: Record<string, string>;
    qc_user_accepted_asset_ids?: string[];
  };
};

export type PreviewSaveResponse = {
  saved_count: number;
  items: Array<{
    product_draft_id: number;
    preview_revision: number;
    /** 保存时被后端剔除的失效引用（不属于本任务/草稿的图片），供界面提示用户重选。 */
    dropped_asset_ids?: string[];
  }>;
};

export type ListingAdvice = {
  level: string;
  action: string;
  recommended_category: string;
  reason: string;
  warning: string;
  required_documents: string[];
  matched_rule_number: number;
  matched_rule: string;
  source: "ai+rules" | "rules";
  notice: string;
};

export function getListingAdvice(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
  input: { title: string; description: string; category_path: string },
): Promise<ListingAdvice> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/items/${draftId}/listing-advice`,
    {
      method: "POST",
      body: { ...input, request_id: crypto.randomUUID() },
    },
  );
}

export async function uploadPreviewAssets(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
  files: File[],
): Promise<{ assets: PreviewImageAsset[] }> {
  const form = new FormData();
  form.append("draft_id", String(draftId));
  files.forEach((file) => form.append("image_files", file));
  return ppUpload(ctx, `/api/product-processing/tasks/${taskId}/preview/assets`, form);
}

/** 把外部图片经后端图床转存成本商品的预览资产，拿到同源地址后即可框选裁剪。 */
export async function importPreviewAssetFromUrl(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
  url: string,
): Promise<{ asset: PreviewImageAsset }> {
  return ppRequest(ctx, `/api/product-processing/tasks/${taskId}/preview/assets/import-url`, {
    method: 'POST',
    body: { draft_id: draftId, url },
  });
}

/**
 * 任务心跳兜底：只取任务摘要（后端在该接口上记心跳）。
 *
 * 应用壳在"存在被页面盯着的运行中任务"时周期性调用，避免处理页因整页刷新/重载被清掉后，
 * 任务被后端判为「用户已离开」而在 90 秒后自动暂停。
 */
export async function keepTaskWatchAlive(taskId: number): Promise<void> {
  await ppRequest(productProcessingApiContext(), `/api/product-processing/tasks/${taskId}/summary`);
}

export function fetchProductPreview(
  ctx: ApiContext,
  taskId: number,
  options: { mediaLimit?: number; itemLimit?: number; itemOffset?: number } = {},
): Promise<PreviewResponse> {
  const params = new URLSearchParams();
  // 0 是有效值：表示只取元数据、不投影图片（后台分页用）。
  if (options.mediaLimit !== undefined && options.mediaLimit >= 0) {
    params.set("media_limit", String(options.mediaLimit));
  }
  if (options.itemLimit && options.itemLimit > 0) {
    params.set("item_limit", String(options.itemLimit));
  }
  if (options.itemOffset && options.itemOffset > 0) {
    params.set("item_offset", String(options.itemOffset));
  }
  const suffix = params.toString() ? `?${params.toString()}` : "";
  return ppRequest(ctx, `/api/product-processing/tasks/${taskId}/preview${suffix}`);
}

export function fetchProductPreviewMedia(
  ctx: ApiContext,
  taskId: number,
  draftIds: number[],
): Promise<PreviewMediaResponse> {
  const unique = [...new Set(draftIds)].filter((value) => Number.isFinite(value) && value > 0);
  if (!unique.length) return Promise.resolve({ items: {} });
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/media?draft_ids=${encodeURIComponent(unique.join(","))}`,
  );
}

export function saveProductPreview(
  ctx: ApiContext,
  taskId: number,
  items: PreviewSavePayload[],
): Promise<PreviewSaveResponse> {
  return ppRequest(ctx, `/api/product-processing/tasks/${taskId}/preview`, {
    method: "PATCH",
    body: { items },
  });
}

export type PreviewExcludeResult = {
  task_id: number;
  /** 排除/恢复后任务级被排除草稿 ID 全量快照，供前端本地同步列表。 */
  excluded_draft_ids: number[];
  /** 本次实际生效（属于该任务）的草稿 ID。 */
  applied_draft_ids: number[];
};

/**
 * 批量排除/恢复预检商品链接。
 *
 * 单次请求写入任务设置并返回轻量结果，不再重建整份预检快照，
 * 因此单条删除快、批量删除/一键剔除只发一次请求，不会触发 30s 超时。
 */
export function excludePreviewItems(
  ctx: ApiContext,
  taskId: number,
  draftIds: number[],
  excluded = true,
): Promise<PreviewExcludeResult> {
  return ppRequest(ctx, `/api/product-processing/tasks/${taskId}/preview/items/exclude`, {
    method: "POST",
    body: { draft_ids: draftIds, excluded },
  });
}

export function regeneratePreviewDetail(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
): Promise<PreviewResponse> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/items/${draftId}/regenerate-detail`,
    { method: "POST", body: {} },
  );
}

export type PreviewImageRegenRequestItem = {
  asset_id: string;
  /** 该图的修改提示词；留空时走「整体更清晰/更保真」的默认增强。 */
  prompt: string;
};

export type PreviewImageRegenJobItem = {
  asset_id: string;
  status: "pending" | "running" | "completed" | "failed";
  error: string;
  new_asset_id?: string;
};

export type PreviewImageRegenJob = {
  job_id: string;
  status: "running" | "completed" | "partial" | "failed";
  total: number;
  done: number;
  failed: number;
  error: string;
  items: PreviewImageRegenJobItem[];
};

export function regeneratePreviewImages(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
  items: PreviewImageRegenRequestItem[],
): Promise<{ job_id: string; status: string; total: number }> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/items/${draftId}/regenerate-images`,
    { method: "POST", body: { items } },
  );
}

export function getPreviewImageRegenJob(
  ctx: ApiContext,
  taskId: number,
  draftId: number,
  jobId: string,
): Promise<PreviewImageRegenJob> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/items/${draftId}/regen-jobs/${encodeURIComponent(jobId)}`,
  );
}

export function finalizeProductPreview(
  ctx: ApiContext,
  taskId: number,
  items: PreviewSavePayload[],
  idempotencyKey: string,
  exportFormat: PreviewExportFormat = "dxm",
): Promise<PreviewFinalizeRun> {
  return ppRequest(ctx, `/api/product-processing/tasks/${taskId}/preview/finalize`, {
    method: "POST", headers: { "Idempotency-Key": idempotencyKey },
    body: { items, export_format: exportFormat },
  });
}

export function getPreviewFinalizeRun(
  ctx: ApiContext,
  taskId: number,
  runId: string,
): Promise<PreviewFinalizeRun> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/finalize/${encodeURIComponent(runId)}`,
  );
}

export function retryPreviewFinalizeRun(
  ctx: ApiContext,
  taskId: number,
  runId: string,
): Promise<PreviewFinalizeRun> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/finalize/${encodeURIComponent(runId)}/retry`,
    { method: "POST", body: {} },
  );
}

/** 该任务的历史导出记录（按时间倒序）：表格文件弄丢后从这里找回并重新下载。 */
export async function listPreviewFinalizeRuns(
  ctx: ApiContext,
  taskId: number,
  limit = 10,
): Promise<PreviewFinalizeRun[]> {
  const payload = await ppRequest<{ runs?: PreviewFinalizeRun[] }>(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/finalize-runs?limit=${limit}`,
  );
  return Array.isArray(payload.runs) ? payload.runs : [];
}

/** 基于已完成预检的最终快照再次生成妙手导入模板（服饰类/非服饰类）。 */
export function exportMiaoshouPreview(
  ctx: ApiContext,
  taskId: number,
  runId: string,
  kind: MiaoshouTemplateKind,
): Promise<MiaoshouExportResponse> {
  return ppRequest(
    ctx,
    `/api/product-processing/tasks/${taskId}/preview/finalize/${encodeURIComponent(runId)}/export-miaoshou`,
    { method: "POST", body: { kind } },
  );
}

/**
 * 妙手模板文件的下载地址：文件此前已生成过时可直接重下，**不重新生成**。
 *
 * 与 exportMiaoshouPreview（现场生成）配对：历史导出里用「已生成 → 直接重下、
 * 未生成 → 生成」两种动作，避免每次想看妙手都重跑一遍生成。
 */
export function miaoshouDownloadUrl(
  taskId: number,
  runId: string,
  kind: MiaoshouTemplateKind,
): string {
  return (
    `/api/product-processing/tasks/${taskId}/preview/finalize/${encodeURIComponent(runId)}` +
    `/miaoshou-download?kind=${encodeURIComponent(kind)}`
  );
}

/** 某次导出对应的店小秘（或妙手）工作簿文件名，供下载时落盘命名。 */
export function miaoshouFileName(kind: MiaoshouTemplateKind, taskId: number): string {
  return `miaoshou_${kind}_task_${taskId}.xlsx`;
}

export function getDraftMedia(
  ctx: ApiContext,
  draftId: number,
): Promise<DraftMediaResponse> {
  return ppRequest(ctx, `/api/product-processing/drafts/${draftId}/media`);
}

export function retryMediaAsset(
  ctx: ApiContext,
  assetId: string,
): Promise<MediaAssetView> {
  return ppRequest(
    ctx,
    `/api/product-processing/media-assets/${encodeURIComponent(assetId)}/retry`,
    { method: "POST", body: {} },
  );
}

/**
 * 处理设置页「SKU 规格图可用性判断」：检测所选链接的 SKU 规格图是否含中文水印、是否为 1:1 方图。
 *
 * `skipTextCheck=true` 时只判尺寸（读已存宽高元数据，零成本），跳过逐张中文 OCR
 * （实测约 277ms/张，4 并发下 1400 张约 98 秒）。
 * `strictSkuSource=true`（严格使用原 SKU 原图）时，非 1:1 或最小边 < 800 的规格原图判不可用、
 * 回退商品主图；默认宽松：这类原图不判死，导出时物理放大到 800×800 后仍用原图。
 */
export function checkDraftSkuAvailability(
  ctx: ApiContext,
  draftIds: number[],
  force = false,
  skipTextCheck = false,
  strictSkuSource = false,
): Promise<DraftSkuAvailabilityResponse> {
  return ppRequest(ctx, `/api/product-processing/drafts/sku-availability`, {
    method: "POST",
    body: {
      draft_ids: draftIds,
      force,
      skip_text_check: skipTextCheck,
      strict_sku_source: strictSkuSource,
    },
  });
}

/**
 * 某个 SKU 导出时会写进表格的图（AI 重绘成品，重绘失败回退避让裁剪）。
 *
 * 预检页直接用它当缩略图，不必先导出表格才能判断效果；首次请求会触发生图并落盘缓存，
 * 导出时复用同一份缓存；`revision` 只用于缓存击穿（判定指纹变化后重新取图）。
 */
export function variantExportPreviewUrl(
  draftId: number,
  variantKey: string,
  revision?: string,
  mode?: string,
  taskId?: number,
): string {
  const ctx = productProcessingApiContext();
  const base = ctx.baseUrl.replace(/\/$/, "");
  // <img> 不会带 X-Workspace-ID 头，工作区改由查询参数传，否则会落到 "local" 空间查不到链接。
  const params = new URLSearchParams({ workspace_id: ctx.workspaceId });
  // 预检页当前选择的策略可能只是本地编辑、尚未保存，必须显式带给后端，
  // 否则后端仍按库里的 auto 处理（never_judged 时直接回退规格原图，不会触发重绘）。
  if (mode) params.set("mode", mode);
  if (taskId) params.set("task_id", String(taskId));
  // 缓存键带上处理算法版本与当前策略：改成 AI 重绘/切模式后旧图仍在浏览器缓存里
  // （后端给了 10 分钟 max-age），不换键会让用户看到「改了没生效」。算法再改一次就升级版本号。
  const version = `sku5${mode ? `-${mode}` : ""}${revision ? `-${revision.slice(0, 12)}` : ""}`;
  params.set("v", version);
  return `${base}/api/product-processing/drafts/${draftId}/variants/${encodeURIComponent(variantKey)}/export-preview?${params.toString()}`;
}
