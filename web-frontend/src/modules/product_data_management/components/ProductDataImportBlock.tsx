import { useCallback, useEffect, useState } from "react";
import {
  BLOCK_COLLECT,
  BLOCK_POD,
  exportProductData,
  importProductData,
  listProductDataAssets,
  type ProductDataAsset,
  type ProductDataImportSummary,
} from "../api/productDataApi";
import { AssetThumbnail } from "./AssetThumbnail";
import "../styles/productDataManagement.css";

/**
 * 嵌入到产品处理 / 精品处理 / POD 定制上传页的「导入资源」区块：
 * 与商品数据管理共用同一份数据，按区块标签（采集生图 / pod生图）加载，导入也强制落到该标签。
 */
export function ProductDataImportBlock({
  block = BLOCK_COLLECT,
  title,
  limit = 12,
  isActive = true,
}: {
  block?: typeof BLOCK_COLLECT | typeof BLOCK_POD;
  title?: string;
  limit?: number;
  isActive?: boolean;
}) {
  const [items, setItems] = useState<ProductDataAsset[]>([]);
  const [total, setTotal] = useState(0);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    try {
      const page = await listProductDataAssets({ block, limit, offset: 0 });
      setItems(page.items);
      setTotal(page.total);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }, [block, limit]);

  useEffect(() => {
    if (!isActive) return;
    void load();
  }, [isActive, load]);

  const runImport = async (file: File) => {
    setBusy("import");
    setError("");
    setNotice("");
    try {
      const summary: ProductDataImportSummary = await importProductData(file, block);
      const bucket = block === BLOCK_POD ? summary.pod : summary.collect;
      setNotice(`已导入到「${block}」${bucket.added} 张` + (bucket.failed ? `，失败 ${bucket.failed} 张` : ""));
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy("");
    }
  };

  const runExport = async () => {
    setBusy("export");
    setError("");
    try {
      await exportProductData({ block });
      setNotice(`已导出「${block}」素材包（${total} 张）`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy("");
    }
  };

  return (
    <section className="pdm-ie-block" aria-label={`${block}资源导入`}>
      <header className="pdm-ie-head">
        <div>
          <h3>
            <em className={`pdm-block-tag${block === BLOCK_POD ? " is-pod" : ""}`}>{block}</em>
            {title ?? "资源导入"}
            <span className="pdm-ie-count">共 {total} 张</span>
          </h3>
          <p>与「商品数据管理」同步，按区块标签加载；支持导入商品数据管理导出的素材包或单张图片。</p>
        </div>
        <div className="pdm-head-actions">
          <label className={`pdm-btn is-primary${busy ? " is-disabled" : ""}`}>
            {busy === "import" ? "导入中…" : "导入"}
            <input
              type="file"
              accept=".zip,image/png,image/jpeg,image/webp"
              hidden
              disabled={Boolean(busy)}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void runImport(file);
              }}
            />
          </label>
          <button type="button" className="pdm-btn" onClick={() => void load()} disabled={Boolean(busy)}>
            刷新
          </button>
          <button type="button" className="pdm-btn" onClick={() => void runExport()} disabled={Boolean(busy) || !total}>
            {busy === "export" ? "导出中…" : "导出该区块"}
          </button>
        </div>
      </header>
      {(error || notice) && (
        <div className={`pdm-alert ${error ? "is-error" : "is-info"}`}>{error || notice}</div>
      )}
      {items.length > 0 && (
        <div className="pdm-ie-strip">
          {items.map((item) => (
            <figure key={item.id} className="pdm-ie-tile" title={`${item.filename} · ${item.owner}`}>
              <AssetThumbnail assetId={item.id} alt={item.filename} enabled={isActive} />
              <figcaption>{item.filename}</figcaption>
            </figure>
          ))}
        </div>
      )}
    </section>
  );
}
