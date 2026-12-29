export type PluginOneboundCaptureStatus =
  | "prepared"
  | "queued"
  | "running"
  | "completed"
  | "partial"
  | "cancelled"
  | "failed"
  | "expired"
  | "started"
  | "finished";

export type PluginOneboundCaptureBatch = {
  batch_id: string;
  parent_batch_id: string;
  page_url: string;
  display_name?: string;
  status: PluginOneboundCaptureStatus;
  cancelled: boolean;
  created_count: number;
  refreshed_count: number;
  skipped_count: number;
  failed_count: number;
  unprocessed_count: number;
  total_count: number;
  error_code: string;
  error_message: string;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
};

export type PluginOneboundCaptureItemStatus = "pending" | "running" | "succeeded" | "failed" | "skipped" | "unprocessed";

export type PluginOneboundCaptureItem = {
  batch_id: string;
  offer_id: string;
  source_url: string;
  source_title: string;
  status: PluginOneboundCaptureItemStatus;
  outcome: "" | "created" | "refreshed" | "skipped" | "failed" | "unprocessed";
  draft_id: number | null;
  price_cny: number | null;
  shop_name: string;
  attempts: number;
  error_code: string;
  error_message: string;
  created_at: string;
  updated_at: string;
};

export type PluginOneboundCaptureBatchPage = {
  items: PluginOneboundCaptureBatch[];
  total: number;
  limit: number;
  offset: number;
};

export type PluginOneboundCaptureItemsPage = {
  items: PluginOneboundCaptureItem[];
  total: number;
  limit: number;
  offset: number;
};

export type PluginOneboundCandidateReviewStatus = "" | "pending" | "confirmed";

export type PluginOneboundCandidate = {
  offer_id: string;
  source_url: string;
  source_title: string;
  review_status: PluginOneboundCandidateReviewStatus;
  draft_id: number | null;
  sku_count: number;
  main_image_url: string;
  price_cny: number | null;
  shop_name: string;
};

export type PluginOneboundCandidatesPage = {
  items: PluginOneboundCandidate[];
  total: number;
};

// 被剔除（未采纳入池）的商品：主要是命中敏感词或超过重量上限。
export type PluginOneboundSkippedItem = {
  offer_id: string;
  source_url: string;
  source_title: string;
  error_code: string;
  error_message: string;
  updated_at: string;
};

export type PluginOneboundSkippedPage = {
  items: PluginOneboundSkippedItem[];
  total: number;
  reason_counts: Record<string, number>;
};

/** 剔除原因的中文标签：error_code → 面向用户的分类。 */
export function pluginSkippedReasonLabel(errorCode: string): string {
  switch (errorCode) {
    case "sensitive_word":
      return "命中敏感词";
    case "weight_limit":
      return "超过重量上限";
    default:
      return "已跳过";
  }
}

export type PluginOneboundSkuRepullState = {
  status: "idle" | "running" | "completed" | "cancelled" | "failed";
  round: number;
  total: number;
  done: number;
  succeeded: number;
  failed: number;
  message: string;
  updated_at: string;
};

export type PluginOneboundConfirmResult = {
  ok: boolean;
  confirmed: Array<{ offer_id: string; action: string; draft_id: number | null }>;
  confirmed_count: number;
};

const STATUS_LABELS: Record<PluginOneboundCaptureStatus, string> = {
  prepared: "等待启动",
  queued: "排队中",
  running: "采集中",
  completed: "采集完成",
  partial: "部分完成",
  cancelled: "已取消",
  failed: "采集失败",
  started: "采集中",
  finished: "采集完成",
  expired: "批次已过期",
};

export function pluginCaptureStatusLabel(status: PluginOneboundCaptureStatus): string {
  return STATUS_LABELS[status];
}

export function isActivePluginCaptureStatus(status: PluginOneboundCaptureStatus): boolean {
  return status === "prepared" || status === "queued" || status === "running" || status === "started";
}

export function isTerminalPluginCaptureStatus(status: PluginOneboundCaptureStatus): boolean {
  return status === "completed"
    || status === "partial"
    || status === "cancelled"
    || status === "failed"
    || status === "expired"
    || status === "finished";
}

export function canRetryPluginCaptureFailures(batch: PluginOneboundCaptureBatch): boolean {
  return isTerminalPluginCaptureStatus(batch.status) && finiteCount(batch.failed_count) > 0;
}

export function pluginCaptureProgress(batch: PluginOneboundCaptureBatch): { completed: number; total: number; percent: number } {
  const unprocessed = finiteCount(batch.unprocessed_count);
  const settled = finiteCount(batch.created_count)
    + finiteCount(batch.refreshed_count)
    + finiteCount(batch.skipped_count)
    + finiteCount(batch.failed_count);
  const total = Number.isFinite(batch.total_count) && batch.total_count >= 0
    ? batch.total_count
    : settled + unprocessed;
  // 进度 = 已处理 / 总数。已处理取「各落定计数之和」与「总数 - 未处理数」的较大值：
  // created / refreshed / skipped / failed 视为已落定，只有 pending/running/unprocessed 未完成；
  // 用「总数 - 未处理」兜底，避免计数未及时回填时进度停滞。
  const completed = Math.max(settled, total - unprocessed);
  const percent = total
    ? Math.max(0, Math.min(100, Math.round((completed / total) * 100)))
    : 0;
  return { completed, total, percent };
}

function finiteCount(value: number): number {
  return Number.isFinite(value) ? Math.max(0, value) : 0;
}
