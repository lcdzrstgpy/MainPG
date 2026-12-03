import { useCallback, useEffect, useRef, useState } from "react";

import { showToast } from "../../../shared/components/toastStore";
import {
  type BusinessSyncJob,
  type BusinessSyncPlan,
  type BusinessSyncTableResult,
  businessSyncDownloadUrl,
  fetchBusinessSyncJob,
  fetchBusinessSyncPlan,
  startBusinessSyncExport,
  uploadBusinessSyncArchive,
} from "../api/businessSyncApi";

const POLL_INTERVAL_MS = 1000;
const POLL_LIMIT = 3600;
const MAX_CONSECUTIVE_POLL_FAILURES = 5;

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(index >= 2 ? 1 : 0)} ${units[index]}`;
}

function jobPercent(job: BusinessSyncJob | null): number {
  if (!job || job.total <= 0) return 0;
  return Math.min(100, Math.round((job.done / job.total) * 100));
}

/**
 * 业务数据同步：白天在办公电脑、晚上在家用电脑时的「合并」方案。
 *
 * 与上方整机迁移的区别：
 *  - 带采集品表（草稿、任务、选品候选等）与业务表，采集品图片素材随包一起走；
 *  - 逐行比较更新时间，只覆盖比目标机更旧的行，本机新采集的数据不会被冲掉；
 *  - 导入后立即生效，不需要重启工作台。
 */
export function BusinessSyncSection() {
  const [plan, setPlan] = useState<BusinessSyncPlan | null>(null);
  const [planError, setPlanError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [exportJob, setExportJob] = useState<BusinessSyncJob | null>(null);
  const [importJob, setImportJob] = useState<BusinessSyncJob | null>(null);
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [refreshKey, setRefreshKey] = useState(0);
  const busyRef = useRef(false);
  const cancelledRef = useRef(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const rangeReady =
    (!dateFrom && !dateTo) || Boolean(dateFrom && dateTo && dateFrom <= dateTo);

  // 日期变化后自动重新统计（防抖 300ms），让用户导出前就看到包会多大。
  useEffect(() => {
    cancelledRef.current = false;
    let alive = true;
    const timer = window.setTimeout(() => {
      setPlanError("");
      setLoading(true);
      fetchBusinessSyncPlan(dateFrom || undefined, dateTo || undefined)
        .then((data) => {
          if (alive) setPlan(data);
        })
        .catch((error) => {
          if (alive) setPlanError(error instanceof Error ? error.message : "读取同步清单失败");
        })
        .finally(() => {
          if (alive) setLoading(false);
        });
    }, 300);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [dateFrom, dateTo, refreshKey]);

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
    };
  }, []);

  const pollJob = useCallback(
    async (
      kind: "export" | "import",
      jobId: string,
      onTick: (job: BusinessSyncJob) => void,
    ): Promise<BusinessSyncJob | null> => {
      let failures = 0;
      for (let step = 0; step < POLL_LIMIT; step += 1) {
        if (cancelledRef.current) return null;
        try {
          const job = await fetchBusinessSyncJob(kind, jobId);
          failures = 0;
          onTick(job);
          if (job.state !== "running") return job;
        } catch (error) {
          failures += 1;
          if (failures >= MAX_CONSECUTIVE_POLL_FAILURES) throw error;
        }
        await new Promise((resolve) => window.setTimeout(resolve, POLL_INTERVAL_MS));
      }
      return null;
    },
    [],
  );

  const runExport = async () => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setExportJob(null);
    try {
      const started = await startBusinessSyncExport(
        dateFrom || undefined,
        dateTo || undefined,
      );
      setExportJob(started);
      const finished = await pollJob("export", started.job_id, setExportJob);
      if (!finished) {
        showToast("导出还在跑，请稍后回本页查看进度", "info");
        return;
      }
      if (finished.state !== "done") {
        showToast(finished.message || "导出失败", "error");
        return;
      }
      const link = document.createElement("a");
      link.href = businessSyncDownloadUrl(started.job_id);
      link.download = "";
      document.body.appendChild(link);
      link.click();
      link.remove();
      showToast(
        `采集品数据包已开始下载（${formatBytes(finished.result?.bytes ?? 0)}，${
          dateFrom && dateTo ? `范围 ${dateFrom} ~ ${dateTo}` : "全量"
        }，含素材 ${finished.result?.asset_files ?? 0} 个），请在两台电脑间传这个文件`,
        "success",
      );
    } catch (error) {
      showToast(error instanceof Error ? error.message : "导出失败", "error");
    } finally {
      busyRef.current = false;
      setBusy(false);
      setRefreshKey((key) => key + 1);
    }
  };

  const runImport = async (file: File) => {
    setPendingFile(null);
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setImportJob(null);
    try {
      const started = await uploadBusinessSyncArchive(file);
      setImportJob(started);
      const finished = await pollJob("import", started.job_id, setImportJob);
      if (!finished) {
        showToast("合并还在跑，请稍后回本页查看结果", "info");
        return;
      }
      if (finished.state !== "done") {
        showToast(finished.message || "导入失败", "error");
        return;
      }
      const added = finished.result?.inserted ?? 0;
      const updated = finished.result?.updated ?? 0;
      showToast(
        `同步完成：新增 ${added} 行、更新 ${updated} 行，已立即生效（无需重启）`,
        "success",
      );
    } catch (error) {
      showToast(error instanceof Error ? error.message : "导入失败", "error");
    } finally {
      busyRef.current = false;
      setBusy(false);
      setRefreshKey((key) => key + 1);
    }
  };

  const runningJob =
    exportJob?.state === "running" ? exportJob : importJob?.state === "running" ? importJob : null;
  const importResult =
    importJob?.state === "done" ? importJob.result : null;
  const tableResults = Array.isArray(importResult?.tables)
    ? (importResult?.tables as BusinessSyncTableResult[])
    : [];
  const noteByTable = new Map((plan?.tables ?? []).map((item) => [item.table, item.note]));

  return (
    <article className="personal-card storage-card">
      <div className="personal-card-title">
        <span className="iconfont icon-swap" aria-hidden="true" />
        <div>
          <h2>采集品与业务数据迁移</h2>
          <small>
            把办公电脑上采集的商品（草稿、处理任务、图片素材）连同订单、对账、店铺指标等业务数据
            打成一个包，带到另一台电脑导入后即可继续处理。逐行比较更新时间，
            <b>不会覆盖本机更新的数据</b>，导入后立即生效、不用重启。
          </small>
        </div>
        <button type="button" onClick={() => setRefreshKey((key) => key + 1)} disabled={busy || loading}>
          {loading ? "读取中…" : "重新读取"}
        </button>
      </div>

      {loading && !plan && (
        <p className="storage-hint">正在统计业务数据量，请稍候…</p>
      )}

      {planError && (
        <p className="storage-hint storage-hint-error" role="alert">
          {planError}
        </p>
      )}

      {plan && (
        <p className="storage-hint">
          本次将同步 {plan.tables.filter((item) => item.available && item.rows > 0).length} 张表、
          共 {plan.total_rows} 行记录，并打包采集品素材 {plan.asset_files} 个
          （{formatBytes(plan.asset_bytes)}）。
          账号密码、接口密钥与机器信息<b>不随包走</b>；导入后图片会自动还原到新电脑的素材目录。
        </p>
      )}

      <div className="sync-range">
        <label className="sync-range-field">
          <span>开始日期</span>
          <input
            type="date"
            value={dateFrom}
            max={dateTo || undefined}
            onChange={(event) => setDateFrom(event.target.value)}
            disabled={busy}
          />
        </label>
        <span className="sync-range-sep">至</span>
        <label className="sync-range-field">
          <span>结束日期</span>
          <input
            type="date"
            value={dateTo}
            min={dateFrom || undefined}
            onChange={(event) => setDateTo(event.target.value)}
            disabled={busy}
          />
        </label>
        <button
          type="button"
          className="sync-range-clear"
          onClick={() => {
            setDateFrom("");
            setDateTo("");
          }}
          disabled={busy || (!dateFrom && !dateTo)}
        >
          清除日期（全量）
        </button>
      </div>

      <p
        className={`sync-range-hint${rangeReady ? "" : " storage-hint-error"}`}
        role={rangeReady ? "status" : "alert"}
      >
        {!rangeReady
          ? "按日期导出时，开始日期和结束日期都要填写，且开始日期不能晚于结束日期。"
          : dateFrom && dateTo
            ? `只导出 ${dateFrom} ~ ${dateTo} 采集/处理的业务数据及对应图片素材；汇率、店铺账号等配置表始终完整导出。`
            : "未选日期时导出全部历史数据；数据量较大时建议先选日期范围，包会小很多。"}
      </p>

      {runningJob && (
        <p className="storage-hint" role="status">
          {runningJob.kind === "export" ? "正在打包" : "正在合并"}：{runningJob.phase}
          {runningJob.total > 0 ? `（${jobPercent(runningJob)}%）` : ""}，请不要关闭工作台。
        </p>
      )}

      {pendingFile && (
        <p className="storage-hint" role="alert">
          即将导入「{pendingFile.name}」（{formatBytes(pendingFile.size)}）。
          只会补上本机缺少的记录、更新比本机更旧的行，本机较新的数据保持不动。
          <button type="button" onClick={() => void runImport(pendingFile)}>
            确认导入
          </button>
          <button type="button" onClick={() => setPendingFile(null)}>
            取消
          </button>
        </p>
      )}

      {importResult && (
        <div className="storage-group" role="status">
          <p className="storage-group-title">上次合并结果</p>
          <p className="storage-hint">
            新增 {importResult.inserted ?? 0} 行、更新 {importResult.updated ?? 0} 行、
            跳过 {importResult.skipped ?? 0} 行
            {importResult.conflict ? `、${importResult.conflict} 行因时间异常未覆盖` : ""}
            {importResult.asset_files
              ? `；还原采集品素材 ${importResult.asset_files} 个（${formatBytes(
                  importResult.asset_bytes ?? 0,
                )}）`
              : ""}
            。
          </p>
          {tableResults.some((item) => item.inserted > 0 || item.updated > 0) && (
            <ul className="storage-category-list">
              {tableResults
                .filter((item) => item.inserted > 0 || item.updated > 0)
                .map((item) => (
                  <li key={item.table} className="storage-category">
                    <label>
                      <span className="storage-category-body">
                        <span className="storage-category-label">
                          {noteByTable.get(item.table) ?? item.table}
                        </span>
                        <span className="storage-category-hint">
                          新增 {item.inserted} · 更新 {item.updated} · 跳过 {item.skipped}
                        </span>
                      </span>
                    </label>
                  </li>
                ))}
            </ul>
          )}
        </div>
      )}

      <div className="storage-actions">
        <button
          type="button"
          onClick={() => void runExport()}
          disabled={busy || loading || !plan || !rangeReady}
        >
          {exportJob?.state === "running" ? "正在打包…" : "导出业务数据包"}
        </button>
        <button
          type="button"
          onClick={() => fileInputRef.current?.click()}
          disabled={busy || loading}
        >
          {importJob?.state === "running" ? "正在合并…" : "导入并合并"}
        </button>
        <input
          ref={fileInputRef}
          type="file"
          accept=".mainpgsync,.zip"
          style={{ display: "none" }}
          onChange={(event) => {
            const file = event.target.files?.[0] ?? null;
            event.target.value = "";
            if (file) setPendingFile(file);
          }}
        />
      </div>
    </article>
  );
}
