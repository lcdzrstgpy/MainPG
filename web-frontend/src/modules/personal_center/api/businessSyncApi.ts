import { apiUrl, getAuthToken, httpJson } from "../../../transport/http/client";

/** 业务数据同步清单：每张业务表在包里带多少行、哪些列被排除。 */
export type BusinessSyncTable = {
  table: string;
  note: string;
  key_columns: string[];
  time_column: string | null;
  /** 按日期范围导出时使用的业务日期列；空表示配置表，始终完整导出。 */
  date_column: string | null;
  excluded_columns: string[];
  rows: number;
  available: boolean;
  filtered?: boolean;
};

export type BusinessSyncPlan = {
  format: string;
  schema_version: number;
  app_version: string;
  database: string;
  workspace_id: string;
  date_from: string | null;
  date_to: string | null;
  /** 素材根目录（本机），导入时会按新机器路径改写。 */
  asset_root: string;
  /** 当前范围内将打包的素材文件数与体积。 */
  asset_files: number;
  asset_bytes: number;
  tables: BusinessSyncTable[];
  total_rows: number;
};

export type BusinessSyncTableResult = {
  table: string;
  rows?: number;
  inserted: number;
  updated: number;
  skipped: number;
  conflict: number;
  missing_columns?: string[];
  skipped_reason?: string;
};

export type BusinessSyncResult = {
  workspace_id: string;
  exported_at?: string;
  app_version?: string;
  asset_files?: number;
  asset_bytes?: number;
  tables: BusinessSyncTableResult[];
  inserted: number;
  updated: number;
  skipped: number;
  conflict: number;
};

export type BusinessSyncJob = {
  job_id: string;
  kind: "export" | "import";
  state: "running" | "done" | "failed";
  phase: string;
  done: number;
  total: number;
  message: string;
      result:
    | {
        path?: string;
        bytes?: number;
        tables?: number | BusinessSyncTableResult[];
        rows?: number;
        asset_files?: number;
        asset_bytes?: number;
        inserted?: number;
        updated?: number;
        skipped?: number;
        conflict?: number;
      }
    | null;
};

function rangeQuery(dateFrom?: string, dateTo?: string): string {
  const params = new URLSearchParams();
  if (dateFrom) params.set("date_from", dateFrom);
  if (dateTo) params.set("date_to", dateTo);
  const query = params.toString();
  return query ? `?${query}` : "";
}

export function fetchBusinessSyncPlan(dateFrom?: string, dateTo?: string): Promise<BusinessSyncPlan> {
  return httpJson<BusinessSyncPlan>(`/api/business-sync/plan${rangeQuery(dateFrom, dateTo)}`);
}

export function startBusinessSyncExport(
  dateFrom?: string,
  dateTo?: string,
): Promise<BusinessSyncJob> {
  return httpJson<BusinessSyncJob>(`/api/business-sync/export${rangeQuery(dateFrom, dateTo)}`, {
    method: "POST",
  });
}

export function fetchBusinessSyncJob(
  kind: "export" | "import",
  jobId: string,
): Promise<BusinessSyncJob> {
  return httpJson<BusinessSyncJob>(`/api/business-sync/${kind}/${jobId}`);
}

/** 业务数据包下载地址（同源相对路径，开发态由 vite 代理到 8010）。 */
export function businessSyncDownloadUrl(jobId: string): string {
  return `/api/business-sync/export/${jobId}/download`;
}

/**
 * 上传业务数据包。
 *
 * 与整机迁移一样走裸 fetch + FormData；包里含采集品记录与图片素材，不含凭证。
 */
export async function uploadBusinessSyncArchive(file: File): Promise<BusinessSyncJob> {
  const body = new FormData();
  body.append("archive", file);
  const token = getAuthToken();
  const response = await fetch(apiUrl("/api/business-sync/import"), {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : undefined,
    body,
  });
  const payload = (await response.json().catch(() => ({}))) as {
    detail?: unknown;
    job_id?: string;
  };
  if (!response.ok) {
    const detail = payload?.detail;
    throw new Error(typeof detail === "string" && detail.trim() ? detail : "业务数据包上传失败");
  }
  return payload as BusinessSyncJob;
}
