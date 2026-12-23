import { useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import {
  addAssets,
  assetFullUrl,
  assetThumbUrl,
  moveAsset,
  promoteToLibrary,
  removeAsset,
  removeFromLibrary,
  selectMainAsset,
  type PrecheckImageTarget,
  type RemovedAssetUndo,
} from "../data/precheckImageModel";
import type { PreviewImageRegenRequestItem } from "../api/productProcessingApi";
import { PrecheckMaterialLibrary } from "./PrecheckMaterialLibrary";
import { PrecheckSourcePool } from "./PrecheckSourcePool";
import type {
  PreviewImageAsset,
  PreviewImageManifest,
  PreviewImageRegen,
} from "../types";

type PrecheckImageManagerProps = {
  assets: PreviewImageAsset[];
  manifest: PreviewImageManifest;
  disabled: boolean;
  qcAcceptedAssetIds: string[];
  onToggleQcAcceptance: (assetId: string) => void;
  onAddFiles: (target: PrecheckImageTarget, files: File[]) => void;
  onManifestChange: (manifest: PreviewImageManifest) => void;
  onPreview: (url: string) => void;
  onUndoAvailable: (undo: RemovedAssetUndo) => void;
  retryingMediaAssetIds?: ReadonlySet<string>;
  onRetryMediaAsset?: (assetId: string) => void;
  onCompose?: () => void;
  /** 可重做的 AI 底图槽位（media_asset_id → kind）。 */
  imageRegen?: PreviewImageRegen[];
  /** 该商品重做作业的进度：运行中显示「重做中 n/N」。 */
  regenState?: { running: boolean; done: number; total: number; error: string };
  /** 提交重做：每张带自己的提示词，后台生成后由上层刷新图片清单。 */
  onRegenerate?: (items: PreviewImageRegenRequestItem[]) => void;
};

const REGEN_KIND_LABELS: Record<PreviewImageRegen["kind"], string> = {
  cover: "首图",
  design_main: "设计主图",
  design_scene: "场景图",
};

const ORIGIN_LABELS: Record<PreviewImageAsset["origin"], string> = {
  source: "来源图",
  generated: "AI 生成",
  dimension: "尺寸图",
  upload: "本地导入",
  // 详情图本地合成（Pillow 把来源图贴进版式）不是 AI 生成，如实标注来源，避免误导用户。
  composite: "来源图合成",
};

const PUBLICATION_LABELS: Record<PreviewImageAsset["publication_status"], string> = {
  local: "待发布",
  materializing: "准备中",
  ready: "待发布",
  publishing: "发布中",
  published: "已发布",
  publish_failed: "发布失败",
};

function FilePicker({
  label,
  target,
  disabled,
  onAddFiles,
}: {
  label: string;
  target: PrecheckImageTarget;
  disabled: boolean;
  onAddFiles: PrecheckImageManagerProps["onAddFiles"];
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  return (
    <>
      <button
        type="button"
        className="btn-mini precheck-add-button"
        disabled={disabled}
        onClick={() => inputRef.current?.click()}
      >
        {label}
      </button>
      <input
        ref={inputRef}
        className="precheck-file-input"
        type="file"
        accept="image/jpeg,image/png,image/webp"
        multiple
        disabled={disabled}
        onChange={(event) => {
          const files = Array.from(event.currentTarget.files ?? []);
          event.currentTarget.value = "";
          if (files.length > 0) onAddFiles(target, files);
        }}
      />
    </>
  );
}

function PreviewAsset({
  asset,
  assetId,
  label,
  onPreview,
}: {
  asset: PreviewImageAsset | undefined;
  assetId: string;
  label: string;
  onPreview: (url: string) => void;
}) {
  const fullUrl = assetFullUrl(asset);
  const thumbUrl = assetThumbUrl(asset);
  return (
    <>
      <button
        type="button"
        className="precheck-asset-preview"
        disabled={!fullUrl}
        aria-label={`预览${label}`}
        onClick={() => fullUrl && onPreview(fullUrl)}
      >
        {thumbUrl ? (
          <img
            src={thumbUrl}
            alt={label}
            loading="lazy"
            onError={(event) => { event.currentTarget.style.visibility = "hidden"; }}
          />
        ) : (
          <span>无预览</span>
        )}
      </button>
      <div className="precheck-asset-meta">
        <span className={`precheck-origin-badge origin-${asset?.origin ?? "missing"}`}>
          {asset ? ORIGIN_LABELS[asset.origin] : "素材缺失"}
        </span>
        {asset && (
          <span className={`precheck-publication status-${asset.publication_status}`}>
            {PUBLICATION_LABELS[asset.publication_status]}
          </span>
        )}
        {asset?.text_review_status === "qc_failed" && (
          <span
            className="precheck-qc-failed-flag"
            title={asset.text_review_reason || "AI 质检未通过，请人工复核"}
          >
            质检未通过
          </span>
        )}
      </div>
      <small title={assetId}>{assetId}</small>
    </>
  );
}

export function PrecheckImageManager({
  assets,
  manifest,
  disabled,
  qcAcceptedAssetIds,
  onToggleQcAcceptance,
  onAddFiles,
  onManifestChange,
  onPreview,
  onUndoAvailable,
  retryingMediaAssetIds = new Set<string>(),
  onRetryMediaAsset,
  onCompose,
  imageRegen,
  regenState,
  onRegenerate,
}: PrecheckImageManagerProps) {
  const assetById = new Map(assets.map((asset) => [asset.id, asset]));

  // 可重做槽位按底层统一素材 id 匹配：轮播清单里存的是代理 id，代理每次投影都
  // 可能换，但 media_asset_id 稳定。
  const regenByMediaId = new Map(
    (imageRegen ?? []).map((entry) => [entry.media_asset_id, entry]),
  );
  const regenEntryFor = (assetId: string): PreviewImageRegen | undefined => {
    const mediaId = assetById.get(assetId)?.media_asset_id;
    return mediaId ? regenByMediaId.get(mediaId) : undefined;
  };

  const [selectedRegen, setSelectedRegen] = useState<Set<string>>(new Set());
  const [regenDialogOpen, setRegenDialogOpen] = useState(false);
  const [regenPrompts, setRegenPrompts] = useState<Record<string, string>>({});
  const [bulkPrompt, setBulkPrompt] = useState("");
  const regenBusy = Boolean(regenState?.running);

  // 用户可能先删图再打开弹窗：提交前只保留当前仍在清单独且可重做的 id。
  const selectedRegenList = [...selectedRegen].filter(
    (assetId) =>
      manifest.carousel_asset_ids.includes(assetId) && Boolean(regenEntryFor(assetId)),
  );

  const toggleRegen = (assetId: string, checked: boolean) => {
    setSelectedRegen((current) => {
      const next = new Set(current);
      if (checked) next.add(assetId);
      else next.delete(assetId);
      return next;
    });
  };

  const closeRegenDialog = () => {
    setRegenDialogOpen(false);
    setBulkPrompt("");
    setRegenPrompts({});
  };

  const submitRegen = () => {
    if (!onRegenerate || selectedRegenList.length === 0) return;
    onRegenerate(
      selectedRegenList.map((assetId) => ({
        asset_id: assetId,
        prompt: String(regenPrompts[assetId] ?? "").trim(),
      })),
    );
    setSelectedRegen(new Set());
    closeRegenDialog();
  };

  const libraryAssetIds = new Set(manifest.library_asset_ids ?? []);
  const sourceAssets = assets.filter((asset) => asset.bucket === "source");
  const processedAssets = assets.filter((asset) => asset.bucket === "processed");
  const materialAssets = [
    ...processedAssets,
    ...sourceAssets.filter((asset) => libraryAssetIds.has(asset.id)),
  ];

  const remove = (target: PrecheckImageTarget, assetId: string) => {
    const result = removeAsset(manifest, target, assetId);
    onManifestChange(result.manifest);
    onUndoAvailable(result.undo);
  };

  const reorderByKeyboard = (
    event: KeyboardEvent<HTMLElement>,
    target: "carousel" | "detail",
    assetId: string,
  ) => {
    if (!event.altKey) return;
    const previous = event.key === "ArrowLeft" || event.key === "ArrowUp";
    const next = event.key === "ArrowRight" || event.key === "ArrowDown";
    if (!previous && !next) return;
    event.preventDefault();
    onManifestChange(moveAsset(manifest, target, assetId, previous ? -1 : 1));
  };

  const mainAssetId = manifest.main_asset_id;

  return (
    <div className={`precheck-image-manager${disabled ? " is-disabled" : ""}`}>
      <PrecheckSourcePool
        assets={sourceAssets}
        libraryAssetIds={libraryAssetIds}
        disabled={disabled}
        retryingMediaAssetIds={retryingMediaAssetIds}
        onPromote={(assetId) => onManifestChange(promoteToLibrary(manifest, assetId))}
        onRetry={onRetryMediaAsset}
        onPreview={onPreview}
      />

      <PrecheckMaterialLibrary
        assets={materialAssets}
        manifest={manifest}
        disabled={disabled}
        qcAcceptedAssetIds={qcAcceptedAssetIds}
        onToggleQcAcceptance={onToggleQcAcceptance}
        onManifestChange={onManifestChange}
        onRemoveFromLibrary={(assetId) => onManifestChange(removeFromLibrary(manifest, assetId))}
        onPreview={onPreview}
        onCompose={onCompose}
      />

      <section className="precheck-manager-section">
        <header>
          <div>
            <h3>轮播图（第 1 张即主图） <span>{manifest.carousel_asset_ids.length}</span></h3>
            <p>第 1 张即主图；删除或排序后自动更新主图。聚焦卡片可按 Alt + 方向键排序。勾选可重做 AI 底图（重做只换底图，不改变排版）。</p>
          </div>
          <FilePicker
            label="添加图片"
            target="carousel"
            disabled={disabled}
            onAddFiles={onAddFiles}
          />
        </header>
        {(regenBusy || regenState?.error || selectedRegenList.length > 0) && (
          <div className="precheck-regen-bar">
            {regenBusy ? (
              <span className="precheck-regen-progress">
                重做中 {regenState?.done ?? 0}/{regenState?.total ?? 0} 张…
              </span>
            ) : (
              <span>已选 {selectedRegenList.length} 张 AI 底图</span>
            )}
            {regenState?.error && !regenBusy && (
              <span className="precheck-regen-error">{regenState.error}</span>
            )}
            <div className="precheck-regen-bar-actions">
              <button
                type="button"
                className="btn-mini primary"
                disabled={disabled || regenBusy || selectedRegenList.length === 0}
                onClick={() => setRegenDialogOpen(true)}
              >
                重做选中
              </button>
              <button
                type="button"
                className="btn-mini"
                disabled={regenBusy}
                onClick={() => setSelectedRegen(new Set())}
              >
                取消选择
              </button>
            </div>
          </div>
        )}
        {manifest.carousel_asset_ids.length === 0 ? (
          <div className="precheck-manager-empty">
            <span>轮播图清单为空（将明确保存为空列表）</span>
            <FilePicker
              label="添加轮播图"
              target="carousel"
              disabled={disabled}
              onAddFiles={onAddFiles}
            />
          </div>
        ) : (
          <div className="precheck-asset-grid output-grid">
            {manifest.carousel_asset_ids.map((assetId, index) => (
              <article
                key={`${assetId}-${index}`}
                className={`precheck-asset-card${mainAssetId === assetId ? " is-selected-main" : ""}`}
                tabIndex={disabled ? -1 : 0}
                aria-label={`轮播图 ${index + 1}，按 Alt 加方向键排序`}
                onKeyDown={(event) => reorderByKeyboard(event, "carousel", assetId)}
              >
                <span className="precheck-order-number">{index + 1}</span>
                {index === 0 && <span className="precheck-main-badge">主图</span>}
                {regenEntryFor(assetId) && (
                  <label className="precheck-regen-select" title="勾选后可重做这张 AI 底图">
                    <input
                      type="checkbox"
                      checked={selectedRegen.has(assetId)}
                      disabled={disabled || regenBusy}
                      onChange={(event) => toggleRegen(assetId, event.currentTarget.checked)}
                    />
                    可重做
                  </label>
                )}
                <PreviewAsset
                  asset={assetById.get(assetId)}
                  assetId={assetId}
                  label={`轮播图 ${index + 1}`}
                  onPreview={onPreview}
                />
                <div className="precheck-card-actions sort-actions">
                  {regenEntryFor(assetId) && (
                    <button
                      type="button"
                      title="只重做这张 AI 底图（不改变排版）"
                      disabled={disabled || regenBusy}
                      onClick={() => {
                        setSelectedRegen(new Set([assetId]));
                        setRegenDialogOpen(true);
                      }}
                    >重做</button>
                  )}
                  <button
                    type="button"
                    aria-label={`轮播图 ${index + 1} 左移`}
                    title="左移"
                    disabled={disabled || index === 0}
                    onClick={() => onManifestChange(moveAsset(manifest, "carousel", assetId, -1))}
                  >←</button>
                  <button
                    type="button"
                    aria-label={`轮播图 ${index + 1} 右移`}
                    title="右移"
                    disabled={disabled || index === manifest.carousel_asset_ids.length - 1}
                    onClick={() => onManifestChange(moveAsset(manifest, "carousel", assetId, 1))}
                  >→</button>
                  <button
                    type="button"
                    disabled={disabled || mainAssetId === assetId}
                    onClick={() => onManifestChange(selectMainAsset(manifest, assetId))}
                  >设主图</button>
                  <button
                    type="button"
                    className="danger"
                    disabled={disabled}
                    onClick={() => remove("carousel", assetId)}
                  >删除</button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      <section className="precheck-manager-section">
        <header>
          <div>
            <h3>详情图 <span>{manifest.detail_asset_ids.length}</span></h3>
            <p>按顺序追加到产品描述；允许明确保存为空。单件精选会自动生成详情图（含一张人物使用图）；质检通过的普通详情图会同步放进轮播。</p>
          </div>
          <div className="precheck-manager-actions">
            <FilePicker
              label="添加图片"
              target="detail"
              disabled={disabled}
              onAddFiles={onAddFiles}
            />
          </div>
        </header>
        {manifest.detail_asset_ids.length === 0 ? (
          <div className="precheck-manager-empty">
            <span>详情图清单为空（将明确保存为空列表）</span>
            <FilePicker
              label="添加详情图"
              target="detail"
              disabled={disabled}
              onAddFiles={onAddFiles}
            />
          </div>
        ) : (
          <div className="precheck-asset-grid output-grid">
            {manifest.detail_asset_ids.map((assetId, index) => (
              <article
                key={`${assetId}-${index}`}
                className="precheck-asset-card"
                tabIndex={disabled ? -1 : 0}
                aria-label={`详情图 ${index + 1}，按 Alt 加方向键排序`}
                onKeyDown={(event) => reorderByKeyboard(event, "detail", assetId)}
              >
                <span className="precheck-order-number">{index + 1}</span>
                <PreviewAsset
                  asset={assetById.get(assetId)}
                  assetId={assetId}
                  label={`详情图 ${index + 1}`}
                  onPreview={onPreview}
                />
                <div className="precheck-card-actions sort-actions">
                  <button
                    type="button"
                    aria-label={`详情图 ${index + 1} 前移`}
                    title="前移"
                    disabled={disabled || index === 0}
                    onClick={() => onManifestChange(moveAsset(manifest, "detail", assetId, -1))}
                  >←</button>
                  <button
                    type="button"
                    aria-label={`详情图 ${index + 1} 后移`}
                    title="后移"
                    disabled={disabled || index === manifest.detail_asset_ids.length - 1}
                    onClick={() => onManifestChange(moveAsset(manifest, "detail", assetId, 1))}
                  >→</button>
                  <button
                    type="button"
                    className="danger"
                    disabled={disabled}
                    onClick={() => remove("detail", assetId)}
                  >删除</button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      {regenDialogOpen && createPortal(
        <div className="precheck-regen-modal" role="dialog" aria-modal="true">
          <div className="precheck-regen-modal-card">
            <header>
              <h3>重做 AI 底图</h3>
              <button type="button" aria-label="关闭" onClick={closeRegenDialog}>×</button>
            </header>
            <p className="precheck-regen-notice">
              重做只会重新生成 <strong>AI 底图</strong>，系统仍按原排版叠加标题与标签，
              <strong>改不了组合排版</strong>。成品图 = 新底图 + 原排版。
            </p>
            <label className="precheck-regen-bulk">
              <span>统一提示词（可选，一键填到全部）</span>
              <div>
                <input
                  value={bulkPrompt}
                  onChange={(event) => setBulkPrompt(event.currentTarget.value)}
                  placeholder="例如：改成正面平视、背景更简洁、光线更柔和"
                />
                <button
                  type="button"
                  className="btn-mini"
                  disabled={!bulkPrompt.trim()}
                  onClick={() => {
                    const value = bulkPrompt.trim();
                    if (!value) return;
                    setRegenPrompts((current) => {
                      const next = { ...current };
                      selectedRegenList.forEach((assetId) => { next[assetId] = value; });
                      return next;
                    });
                  }}
                >应用到全部</button>
              </div>
            </label>
            <ul className="precheck-regen-list">
              {selectedRegenList.map((assetId, index) => {
                const asset = assetById.get(assetId);
                const entry = regenEntryFor(assetId);
                const thumb = assetThumbUrl(asset) || assetFullUrl(asset);
                return (
                  <li key={assetId}>
                    <div className="precheck-regen-thumb">
                      {thumb ? <img src={thumb} alt={`重做图 ${index + 1}`} /> : <span>无预览</span>}
                      <small>{entry ? REGEN_KIND_LABELS[entry.kind] : "AI 底图"}</small>
                    </div>
                    <textarea
                      value={regenPrompts[assetId] ?? ""}
                      maxLength={600}
                      onChange={(event) => {
                        const value = event.currentTarget.value;
                        setRegenPrompts((current) => ({ ...current, [assetId]: value }));
                      }}
                      placeholder="这张要改什么？留空 = 整体更清晰、更还原商品"
                    />
                  </li>
                );
              })}
            </ul>
            <footer>
              <button type="button" className="btn-mini" onClick={closeRegenDialog}>取消</button>
              <button
                type="button"
                className="btn-mini primary"
                disabled={regenBusy || selectedRegenList.length === 0}
                onClick={submitRegen}
              >
                开始重做（{selectedRegenList.length} 张）
              </button>
            </footer>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}

export default PrecheckImageManager;
