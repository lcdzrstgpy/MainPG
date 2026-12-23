import { ppRequest, ppUpload } from "../../product_processing/api/client";
import { productProcessingApiContext } from "../../product_processing/api/context";

const base = "/api/sourcing-ledger";

export type LedgerStatus =
  | "ready"
  | "low_profit"
  | "needs_price"
  | "needs_source"
  | "needs_source_cost"
  | "needs_site"
  | "unmatched_source"
  | "in_library";

export type LedgerProfit = {
  net_profit?: string;
  profit_rate?: string;
  gross_profit?: string;
  total_cost?: string;
  [key: string]: unknown;
};

export type LedgerSourceImage = {
  id: string;
  image_url: string;
  position?: number;
};

export type LedgerSource = {
  id: string;
  source_url: string;
  source_title: string;
  shop_name?: string;
  main_image_url?: string;
  offer_id?: string;
  price_cny: string;
  moq: number;
  domestic_freight_cny: string;
  weight_kg: string;
  weight_estimated?: boolean;
  landed_cost_cny: string;
  is_primary: boolean | number;
  source_kind?: string;
  note?: string;
  images?: LedgerSourceImage[];
  profit?: LedgerProfit;
};

export type LedgerItem = {
  skc: string;
  title: string;
  image_url: string;
  site: string;
  site_code: string;
  market_skc_id: string;
  market_skc_code: string;
  sku_count: number;
  original_min: string;
  adjusted_min: string;
  price_sku_ref?: string;
  captured_at: string;
  source_count: number;
  best_source: Partial<LedgerSource>;
  profit: LedgerProfit;
  status: LedgerStatus;
  in_library: boolean;
  weight_estimated?: boolean;
  batch_id?: string;
  batch_label?: string;
  store_name?: string;
};

export type LedgerBatchOption = {
  batch_id: string;
  label: string;
  count: number;
};

export type LedgerDeclaredPrice = {
  id?: string;
  sku_ref?: string;
  sku_id: string;
  sku_merchant_code: string;
  sku_attribute_text: string;
  original_price_cny: string;
  adjusted_price_cny: string;
  site: string;
  captured_at: string;
  selected?: boolean;
  manual?: boolean;
};

export type LedgerItemDetail = {
  skc: string;
  market_skc_id?: string;
  title: string;
  image_url: string;
  site: string;
  site_code: string;
  site_labels: string[];
  sites: Array<{ site_code: string; display_name: string }>;
  store_name?: string;
  stores?: string[];
  sources: LedgerSource[];
  declared_prices: LedgerDeclaredPrice[];
  original_min: string;
  adjusted_min: string;
  price_selection?: string;
  in_library: boolean;
};

export type LedgerSourcePayload = {
  source_url?: string;
  source_title?: string;
  shop_name?: string;
  main_image_url?: string;
  price_cny?: string;
  moq?: number;
  domestic_freight_cny?: string;
  weight_kg?: string;
  note?: string;
  offer_id?: string;
};

const context = () => productProcessingApiContext();

export const sourcingLedgerApi = {
  listItems: (params: { status?: string; site?: string; keyword?: string; batch?: string; store?: string; limit?: number; offset?: number }) => {
    const query = new URLSearchParams();
    if (params.status) query.set("status", params.status);
    if (params.site) query.set("site", params.site);
    if (params.keyword) query.set("keyword", params.keyword);
    if (params.batch) query.set("batch", params.batch);
    if (params.store) query.set("store", params.store);
    query.set("limit", String(params.limit ?? 200));
    query.set("offset", String(params.offset ?? 0));
    return ppRequest<{
      items: LedgerItem[];
      total: number;
      counts: Record<string, number>;
      batches: LedgerBatchOption[];
      stores: string[];
      store_names: string[];
    }>(context(), `${base}/items?${query.toString()}`);
  },
  getItem: (skc: string, site = "") =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}${site ? `?site=${encodeURIComponent(site)}` : ""}`,
    ),
  setItemSite: (skc: string, siteCode: string) =>
    ppRequest<LedgerItemDetail>(context(), `${base}/items/${encodeURIComponent(skc)}/site`, {
      method: "POST",
      body: { site_code: siteCode },
    }),
  setItemStore: (skc: string, storeName: string) =>
    ppRequest<LedgerItemDetail>(context(), `${base}/items/${encodeURIComponent(skc)}/store`, {
      method: "POST",
      body: { store_name: storeName },
    }),
  setPriceSelection: (skc: string, skuRef: string) =>
    ppRequest<LedgerItemDetail>(context(), `${base}/items/${encodeURIComponent(skc)}/price-selection`, {
      method: "POST",
      body: { sku_ref: skuRef },
    }),
  deleteDeclaredPrice: (skc: string, rowId: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/declared/${encodeURIComponent(rowId)}`,
      { method: "DELETE" },
    ),
  setManualPrice: (skc: string, priceCny: string) =>
    ppRequest<LedgerItemDetail>(context(), `${base}/items/${encodeURIComponent(skc)}/declared`, {
      method: "POST",
      body: { price_cny: priceCny },
    }),
  createSource: (skc: string, payload: LedgerSourcePayload) =>
    ppRequest<LedgerItemDetail>(context(), `${base}/items/${encodeURIComponent(skc)}/sources`, {
      method: "POST",
      body: payload,
    }),
  updateSource: (skc: string, sourceId: string, payload: LedgerSourcePayload) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}`,
      { method: "PATCH", body: payload },
    ),
  deleteSource: (skc: string, sourceId: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}`,
      { method: "DELETE" },
    ),
  setPrimarySource: (skc: string, sourceId: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}/primary`,
      { method: "POST" },
    ),
  addSourceImage: (skc: string, sourceId: string, imageUrl: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}/images`,
      { method: "POST", body: { image_url: imageUrl } },
    ),
  setSourceMainImage: (skc: string, sourceId: string, imageUrl: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}/main-image`,
      { method: "POST", body: { image_url: imageUrl } },
    ),
  removeSourceImage: (skc: string, sourceId: string, imageId: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}/images/${encodeURIComponent(imageId)}`,
      { method: "DELETE" },
    ),
  removeSourceMainImage: (skc: string, sourceId: string) =>
    ppRequest<LedgerItemDetail>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/sources/${encodeURIComponent(sourceId)}/main-image`,
      { method: "DELETE" },
    ),
  setWeights: (skcs: string[], weightKg: string) =>
    ppRequest<{ updated: number; skcs: string[]; weight_kg: string }>(context(), `${base}/weights`, {
      method: "POST",
      body: { skcs, weight_kg: weightKg },
    }),
  setStores: (skcs: string[], storeName: string) =>
    ppRequest<{ updated: number; store_name: string }>(context(), `${base}/stores`, {
      method: "POST",
      body: { skcs, store_name: storeName },
    }),
  deleteItems: (skcs: string[]) =>
    ppRequest<{ deleted: string[]; sources: number; declared: number; images: number }>(
      context(),
      `${base}/items/delete`,
      { method: "POST", body: { skcs } },
    ),
  listSites: async () =>
    (await ppRequest<{ sites: Array<{ site_code: string; display_name: string }> }>(context(), `${base}/sites`)).sites,
  enterLibrary: (skc: string, site: string, sourceId = "") =>
    ppRequest<{ library: unknown; profit: LedgerProfit; site_code: string }>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/library`,
      { method: "POST", body: { site, source_id: sourceId } },
    ),
  leaveLibrary: (skc: string, site: string) =>
    ppRequest<{ deleted: boolean }>(
      context(),
      `${base}/items/${encodeURIComponent(skc)}/library?site=${encodeURIComponent(site)}`,
      { method: "DELETE" },
    ),
  /** 导出勾选商品或全部商品：migrateMode 控制写「未核价 / 已核价 / 全部」sheet。 */
  exportItems: async (params: {
    scope: "all" | "selected";
    skcs?: string[];
    migrateMode?: "all" | "pending" | "priced";
  }): Promise<void> => {
    const api = context();
    const query = new URLSearchParams({
      scope: params.scope,
      migrate_mode: params.migrateMode ?? "all",
      skcs: (params.skcs ?? []).join(","),
    });
    const response = await fetch(`${api.baseUrl}${base}/export?${query.toString()}`, {
      headers: {
        "X-Workspace-ID": api.workspaceId,
        ...(api.token ? { Authorization: `Bearer ${api.token}` } : {}),
      },
    });
    if (!response.ok) {
      const text = await response.text().catch(() => "");
      throw new Error(text || `导出失败: ${response.status}`);
    }
    triggerDownload(await response.blob(), exportFileName());
  },
  importItems: async (
    file: File,
    migrateMode: "auto" | "pending" | "priced" = "auto",
  ): Promise<LedgerImportSummary> => {
    const api = context();
    const form = new FormData();
    form.append("file", file);
    form.append("migrate_mode", migrateMode);
    form.append("workspace", api.workspaceId);
    return ppUpload<LedgerImportSummary>(api, `${base}/import`, form);
  },
};

export type LedgerImportSummary = {
  rows: number;
  products: number;
  sources: number;
  declared: number;
  skipped: number;
  warnings: string[];
};

function exportFileName(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `货源与利润迁移-${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}.xlsx`;
}

/** blob 下载：延迟回收对象 URL，避免个别浏览器下到空文件。 */
export function triggerDownload(blob: Blob, filename: string): void {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}
