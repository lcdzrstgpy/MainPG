import { apiRequest, getApiToken } from "../../../shared/api/apiClient";
import { productProcessingApiContext } from "../../product_processing/api/context";

export const BLOCK_COLLECT = "采集生图";
export const BLOCK_POD = "pod生图";
export const DATA_BLOCKS = [BLOCK_COLLECT, BLOCK_POD] as const;
export type DataBlock = (typeof DATA_BLOCKS)[number];

export type ProductDataAsset = {
  id: string;
  block: DataBlock | string;
  /** 来源类型：产品处理为 generated/composite/media，POD 为 template/template_view/... */
  origin: string;
  kind: string;
  filename: string;
  content_type: string;
  byte_size: number;
  width: number;
  height: number;
  preview_url: string;
  public_url: string;
  /** 所属商品/货号；POD 素材没有货号，退到种类名。 */
  owner: string;
  owner_id: string;
  status: string;
  updated_at: string;
};

export type ProductDataAssetPage = {
  items: ProductDataAsset[];
  total: number;
  counts: Record<string, number>;
  origins: Record<string, number>;
  offset: number;
  limit: number;
};

export type ProductDataImportSummary = {
  block: string;
  collect: { added: number; skipped: number; failed: number };
  pod: { added: number; skipped: number; failed: number };
  warnings: string[];
};

const BASE = "/api/product-data";

export function listProductDataAssets(params: {
  block?: string;
  keyword?: string;
  origin?: string;
  limit?: number;
  offset?: number;
}): Promise<ProductDataAssetPage> {
  const query = new URLSearchParams();
  if (params.block) query.set("block", params.block);
  if (params.keyword) query.set("keyword", params.keyword);
  if (params.origin) query.set("origin", params.origin);
  query.set("limit", String(params.limit ?? 200));
  query.set("offset", String(params.offset ?? 0));
  return apiRequest(`${BASE}/assets?${query.toString()}`, { headers: authHeaders() });
}

/** 素材本体：直接给 <img src>，令牌由 fetch 层换成 blob。 */
export async function fetchAssetBlob(assetId: string): Promise<Blob> {
  const response = await fetch(`${BASE}/assets/${encodeURIComponent(assetId)}/content`, {
    headers: authHeaders(),
  });
  if (!response.ok) throw new Error(`素材读取失败（${response.status}）`);
  return response.blob();
}

/** 按区块标签导出素材包（manifest.json + assets/）。 */
export async function exportProductData(params: {
  block?: string;
  ids?: string[];
}): Promise<void> {
  const query = new URLSearchParams();
  if (params.block) query.set("block", params.block);
  if (params.ids?.length) query.set("ids", params.ids.join(","));
  const response = await fetch(`${BASE}/export?${query.toString()}`, { headers: authHeaders() });
  if (!response.ok) throw new Error(`导出失败（${response.status}）`);
  download(await response.blob(), `商品数据-${params.block || "全部"}-${stamp()}.zip`);
}

export async function exportProductDataIndex(block?: string): Promise<void> {
  const query = new URLSearchParams();
  if (block) query.set("block", block);
  const response = await fetch(`${BASE}/export/index?${query.toString()}`, { headers: authHeaders() });
  if (!response.ok) throw new Error(`导出清单失败（${response.status}）`);
  download(await response.blob(), `商品数据清单-${stamp()}.csv`);
}

/** 导入素材包：目标区块可强制指定，留空按包内 manifest 的区块标签归类。 */
export async function importProductData(file: File, block?: string): Promise<ProductDataImportSummary> {
  const form = new FormData();
  form.append("file", file);
  const query = block ? `?block=${encodeURIComponent(block)}` : "";
  const response = await fetch(`${BASE}/import${query}`, {
    method: "POST",
    body: form,
    headers: authHeaders(),
  });
  if (!response.ok) {
    const text = await response.text().catch(() => "");
    throw new Error(text || `导入失败（${response.status}）`);
  }
  return (await response.json()) as ProductDataImportSummary;
}

function authHeaders(): Record<string, string> {
  const token = getApiToken();
  // 产品处理/POD 素材都按工作区隔离，缺了 X-Workspace-ID 会落到 "local" 空间。
  const workspaceId = productProcessingApiContext().workspaceId;
  return {
    "X-Workspace-ID": workspaceId,
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

function stamp(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`;
}

function download(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
