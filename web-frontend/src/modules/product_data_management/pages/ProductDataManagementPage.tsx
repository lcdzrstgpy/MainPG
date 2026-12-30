import { useCallback, useEffect, useMemo, useState } from "react";
import {
  BLOCK_COLLECT,
  BLOCK_POD,
  DATA_BLOCKS,
  exportProductData,
  exportProductDataIndex,
  importProductData,
  listProductDataAssets,
  type ProductDataAsset,
  type ProductDataImportSummary,
} from "../api/productDataApi";
import { AssetThumbnail } from "../components/AssetThumbnail";
import "../styles/productDataManagement.css";

const PAGE_SIZE = 60;

/** 来源类型的中文名：两套来源的 origin/kind 混在一列里，统一翻成人话。 */
const ORIGIN_LABELS: Record<string, string> = {
  generated: "生成图",
  composite: "合成图",
  source: "采集原图",
  media: "媒体素材",
  template: "模板图",
  template_view: "模板视图",
  free_reference: "自由定制参考",
  replica_source: "复刻原图",
  replica_reference: "复刻参考",
  fission_source: "裂变原图",
  import: "导入素材",
};

function originLabel(origin: string): string {
  return ORIGIN_LABELS[origin] ?? (origin || "未分类");
}

function formatSize(bytes: number): string {
  if (!bytes) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export function ProductDataManagementPage({ isActive = true }: { isActive?: boolean }) {
  const [block, setBlock] = useState<string>("");
  const [keywordDraft, setKeywordDraft] = useState("");
  const [keyword, setKeyword] = useState("");
  const [origin, setOrigin] = useState("");
  const [items, setItems] = useState<ProductDataAsset[]>([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [origins, setOrigins] = useState<Record<string, number>>({});
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [selected, setSelected] = useState<string[]>([]);

  const load = useCallback(
    async (nextOffset = 0) => {
      setLoading(true);
      setError("");
      try {
        const page = await listProductDataAssets({
          block,
          keyword,
          origin,
          limit: PAGE_SIZE,
          offset: nextOffset,
        });
        setItems(page.items);
        setTotal(page.total);
        setCounts(page.counts ?? {});
        setOrigins(page.origins ?? {});
        setOffset(page.offset);
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : String(cause));
      } finally {
        setLoading(false);
      }
    },
    [block, keyword, origin],
  );

  useEffect(() => {
    if (!isActive) return;
    void load(0);
  }, [isActive, load]);

  const pageSelected = useMemo(
    () => items.filter((item) => selected.includes(item.id)).length,
    [items, selected],
  );

  const toggleSelect = (id: string) => {
    setSelected((current) =>
      current.includes(id) ? current.filter((value) => value !== id) : [...current, id],
    );
  };

  const toggleSelectPage = () => {
    setSelected((current) => {
      const ids = items.map((item) => item.id);
      const allSelected = ids.length > 0 && ids.every((id) => current.includes(id));
      return allSelected ? current.filter((id) => !ids.includes(id)) : [...new Set([...current, ...ids])];
    });
  };

  const runExport = async (scope: "all" | "selected", blockFilter = block) => {
    setBusy("export");
    setError("");
    setNotice("");
    try {
      await exportProductData({
        block: blockFilter,
        ids: scope === "selected" ? selected : undefined,
      });
      setNotice(scope === "selected" ? `已导出选中 ${selected.length} 张素材` : "已导出素材包");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy("");
    }
  };

  const runExportIndex = async () => {
    setBusy("index");
    setError("");
    try {
      await exportProductDataIndex(block);
      setNotice("已导出素材清单（CSV）");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy("");
    }
  };

  const runImport = async (file: File) => {
    setBusy("import");
    setError("");
    setNotice("");
    try {
      const summary: ProductDataImportSummary = await importProductData(file, block || undefined);
      const added = summary.collect.added + summary.pod.added;
      const failed = summary.collect.failed + summary.pod.failed;
      setNotice(
        `导入完成：新增 ${added} 张（采集生图 ${summary.collect.added} / pod生图 ${summary.pod.added}）` +
          (failed ? `，失败 ${failed} 张` : "") +
          (summary.warnings.length ? `。${summary.warnings.slice(0, 3).join("；")}` : ""),
      );
      await load(0);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy("");
    }
  };

  const originOptions = Object.entries(origins).sort((a, b) => b[1] - a[1]);

  return (
    <div className="pdm-page">
      <header className="pdm-head">
        <div>
          <h2>商品数据管理</h2>
          <p className="pdm-sub">
            同步产品处理、精选处理与 POD 定制上传的全部素材，按区块标签统一管理；导入导出用于资源迁移。
          </p>
        </div>
        <div className="pdm-head-actions">
          <button type="button" className="pdm-btn" onClick={() => void load(offset)} disabled={loading}>
            刷新
          </button>
          <button
            type="button"
            className="pdm-btn"
            onClick={() => void runExportIndex()}
            disabled={Boolean(busy)}
          >
            {busy === "index" ? "导出中…" : "导出清单"}
          </button>
          <button
            type="button"
            className="pdm-btn"
            onClick={() => void runExport("all")}
            disabled={Boolean(busy)}
            title="按当前区块标签导出素材包（包含 manifest.json 与图片本体）"
          >
            {busy === "export" ? "导出中…" : `导出素材包${block ? `（${block}）` : ""}`}
          </button>
          <label className={`pdm-btn is-primary${busy ? " is-disabled" : ""}`}>
            {busy === "import" ? "导入中…" : `导入素材包${block ? `（${block}）` : ""}`}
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
        </div>
      </header>

      <div className="pdm-block-tabs">
        <button
          type="button"
          className={`pdm-block-tab${block === "" ? " is-active" : ""}`}
          onClick={() => setBlock("")}
        >
          全部 <span>{total ? counts[BLOCK_COLLECT] + counts[BLOCK_POD] : 0}</span>
        </button>
        {DATA_BLOCKS.map((name) => (
          <button
            key={name}
            type="button"
            className={`pdm-block-tab${block === name ? " is-active" : ""}`}
            onClick={() => setBlock(name)}
            title={name === BLOCK_COLLECT ? "来自产品处理 / 精选处理" : "来自 POD 定制上传"}
          >
            <em className={`pdm-block-tag${name === BLOCK_POD ? " is-pod" : ""}`}>{name}</em>
            <span>{counts[name] ?? 0}</span>
          </button>
        ))}
      </div>

      <div className="pdm-toolbar">
        <div className="pdm-search">
          <input
            value={keywordDraft}
            placeholder="搜索文件名 / 所属商品"
            onChange={(event) => setKeywordDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                setKeyword(keywordDraft.trim());
                setOffset(0);
              }
            }}
          />
          <button
            type="button"
            className="pdm-btn"
            onClick={() => {
              setKeyword(keywordDraft.trim());
              setOffset(0);
            }}
          >
            搜索
          </button>
          {keyword && (
            <button
              type="button"
              className="pdm-btn is-ghost"
              onClick={() => {
                setKeyword("");
                setKeywordDraft("");
              }}
            >
              清除
            </button>
          )}
        </div>
        <div className="pdm-origin-filter">
          <button
            type="button"
            className={`pdm-chip${origin === "" ? " is-active" : ""}`}
            onClick={() => setOrigin("")}
          >
            全部来源
          </button>
          {originOptions.map(([name, count]) => (
            <button
              key={name}
              type="button"
              className={`pdm-chip${origin === name ? " is-active" : ""}`}
              onClick={() => setOrigin(name)}
            >
              {originLabel(name)} <span>{count}</span>
            </button>
          ))}
        </div>
        {selected.length > 0 && (
          <div className="pdm-selection">
            <span>已选 {selected.length} 张</span>
            <button
              type="button"
              className="pdm-btn is-primary"
              onClick={() => void runExport("selected")}
              disabled={Boolean(busy)}
            >
              导出已选
            </button>
            <button type="button" className="pdm-btn is-ghost" onClick={() => setSelected([])}>
              取消选择
            </button>
          </div>
        )}
      </div>

      {error && <div className="pdm-alert is-error">{error}</div>}
      {notice && <div className="pdm-alert is-info">{notice}</div>}

      <div className="pdm-table-wrap">
        <table className="pdm-table">
          <thead>
            <tr>
              <th className="pdm-check">
                <input
                  type="checkbox"
                  checked={items.length > 0 && pageSelected === items.length}
                  onChange={toggleSelectPage}
                  aria-label="选择本页"
                />
              </th>
              <th>预览</th>
              <th>区块标签</th>
              <th>所属商品 / 素材</th>
              <th>文件名</th>
              <th>来源类型</th>
              <th>尺寸</th>
              <th>大小</th>
              <th>更新时间</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.id} className={selected.includes(item.id) ? "is-selected" : ""}>
                <td className="pdm-check">
                  <input
                    type="checkbox"
                    checked={selected.includes(item.id)}
                    onChange={() => toggleSelect(item.id)}
                    aria-label={`选择 ${item.filename}`}
                  />
                </td>
                <td>
                  <AssetThumbnail assetId={item.id} alt={item.filename} enabled={isActive} />
                </td>
                <td>
                  <em className={`pdm-block-tag${item.block === BLOCK_POD ? " is-pod" : ""}`}>
                    {item.block}
                  </em>
                </td>
                <td className="pdm-owner">{item.owner || "—"}</td>
                <td className="pdm-filename" title={item.filename}>
                  {item.filename || "—"}
                </td>
                <td>{originLabel(item.origin)}</td>
                <td>{item.width ? `${item.width}×${item.height}` : "—"}</td>
                <td>{formatSize(item.byte_size) || "—"}</td>
                <td>{item.updated_at ? item.updated_at.slice(0, 16).replace("T", " ") : "—"}</td>
              </tr>
            ))}
            {!loading && items.length === 0 && (
              <tr>
                <td colSpan={9} className="pdm-empty">
                  暂无素材：产品处理 / 精选处理生成图片、POD 定制上传模板图后会自动同步到这里。
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <footer className="pdm-pager">
        <span>
          共 {total} 张，当前 {offset + 1}-{Math.min(offset + PAGE_SIZE, total)}
        </span>
        <button
          type="button"
          className="pdm-btn"
          disabled={offset === 0 || loading}
          onClick={() => void load(Math.max(0, offset - PAGE_SIZE))}
        >
          上一页
        </button>
        <button
          type="button"
          className="pdm-btn"
          disabled={offset + PAGE_SIZE >= total || loading}
          onClick={() => void load(offset + PAGE_SIZE)}
        >
          下一页
        </button>
      </footer>
    </div>
  );
}
