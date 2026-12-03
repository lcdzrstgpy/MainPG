import { apiUrl, getAuthToken, httpJson } from "../../../transport/http/client";

/** 业务数据同步清单：每张业务表在包里带多少行、哪些列被排除。 */
export type BusinessSyncTable = {
  table: string;
  note: string;
  key_columns: string[];
  time_column: string | null;
  excluded_columns: string[];
  rows: number;
  available: boolean;
};

export type BusinessSyncPlan = {
  format: string;
  schema_version: number;
  app_version: string;
  database: string;
  workspace_id: string;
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
        inserted?: number;
        updated?: number;
        skipped?: number;
        conflict?: number;
      }
    | null;
};

export function fetchBusinessSyncPlan(): Promise<BusinessSyncPlan> {
  return httpJson<BusinessSyncPlan>("/api/business-sync/plan");
}

export function startBusinessSyncExport(): Promise<BusinessSyncJob> {
  return httpJson<BusinessSyncJob>("/api/business-sync/export", { method: "POST" });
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
 * 与整机迁移一样走裸 fetch + FormData；只是包体小得多（只含 JSONL，不含素材）。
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
