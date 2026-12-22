import { useState } from 'react';
import { createPortal } from 'react-dom';

import { ppRequest } from '../api/client';
import { productProcessingApiContext } from '../api/context';
import { variantPresentation } from '../data/skuPresentation';
import type { DraftVariant } from '../types';

const API_BASE = '/api/product-processing';

/** 单件精选的画廊草稿：只依赖裁剪后的摘要字段。 */
export type MarketingSkuDraft = {
  id: number;
  title?: string;
  image_url?: string;
  raw_payload?: {
    platform?: string;
    source_platform?: string;
    currency?: string;
    price_currency?: string;
    image_url?: string;
    main_image_url?: string;
    source_image_urls?: string[];
    source_variant_records?: DraftVariant[];
    source_variant_records_all?: DraftVariant[];
    sku_name_edits?: Record<string, string>;
    sku_name_deletes?: string[];
  } | null;
};

type Props = {
  draft: MarketingSkuDraft;
  onClose: () => void;
  /** 保存成功后回传后端最新草稿，调用方用它更新列表里的 SKU 数。 */
  onSaved: (draft: MarketingSkuDraft) => void;
};

function variantLabel(variant: DraftVariant): string {
  return Object.values(variant.attributes || {})
    .map((value) => String(value ?? '').trim())
    .filter(Boolean)
    .join('/');
}

function variantKey(variant: DraftVariant, index: number): string {
  return String(variant.sku_id || variant.source_sku_id || variantLabel(variant) || index);
}

/**
 * 单件精选「管理 SKU」侧栏：与 AI 处理草稿池同口径（改名 / 删除 / 恢复 /
 * 按序号批量删除），保存后直接写回草稿；被删除的 SKU 不会进入后续精选处理。
 */
export function MarketingSkuDrawer({ draft, onClose, onSaved }: Props) {
  const raw = draft.raw_payload || {};
  const variants = Array.isArray(raw.source_variant_records_all)
    ? raw.source_variant_records_all
    : Array.isArray(raw.source_variant_records) ? raw.source_variant_records : [];
  const [skuEdits, setSkuEdits] = useState<Record<string, string>>(() => ({
    ...(raw.sku_name_edits || {}),
  }));
  const [skuDeletes, setSkuDeletes] = useState<string[]>(() => [...(raw.sku_name_deletes || [])]);
  const [rangeStart, setRangeStart] = useState('');
  const [rangeEnd, setRangeEnd] = useState('');
  const [rangeTip, setRangeTip] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const deleted = new Set(skuDeletes);
  const isDeleted = (variant: DraftVariant, index: number) =>
    deleted.has(variantKey(variant, index)) || deleted.has(variantLabel(variant));
  // 未删除保持原序在前，已删除自动置队尾，便于连续批量删除。
  const orderedVariants = variants
    .map((variant, index) => ({ variant, index }))
    .sort((left, right) => Number(isDeleted(left.variant, left.index)) - Number(isDeleted(right.variant, right.index)))
    .map((entry) => entry.variant);
  const deletedCount = variants.filter((variant, index) => isDeleted(variant, index)).length;
  const fallbackImage = draft.image_url || raw.image_url || raw.main_image_url || raw.source_image_urls?.[0] || '';
  const legacyTemuCurrency =
    String(raw.platform || raw.source_platform || '').toLowerCase() === 'temu'
      ? String(raw.currency || raw.price_currency || '')
      : '';

  const toggleDelete = (variant: DraftVariant, index: number) => {
    const key = variantKey(variant, index);
    if (!isDeleted(variant, index) && variants.length - deletedCount <= 1) {
      setError('每个商品至少保留 1 个 SKU，不能全部删除');
      return;
    }
    setError('');
    setSkuDeletes((current) => {
      const next = new Set(current);
      if (next.has(key) || next.has(variantLabel(variant))) {
        next.delete(key);
        next.delete(variantLabel(variant));
      } else {
        next.add(key);
      }
      return Array.from(next);
    });
  };

  const changeValue = (variant: DraftVariant, index: number, value: string) => {
    const key = variantKey(variant, index);
    setSkuEdits((current) => ({ ...current, [key]: value }));
  };

  const applyRangeDelete = () => {
    const start = Number(rangeStart);
    const end = Number(rangeEnd);
    if (
      !Number.isInteger(start) ||
      !Number.isInteger(end) ||
      start < 1 ||
      end < start ||
      end > orderedVariants.length
    ) {
      setRangeTip(`请输入有效范围（1-${orderedVariants.length}）`);
      return;
    }
    const keys = orderedVariants
      .slice(start - 1, end)
      .map((variant) => variantKey(variant, variants.indexOf(variant)));
    const next = new Set([...skuDeletes, ...keys]);
    if (variants.length > 0 && variants.every((variant, index) => next.has(variantKey(variant, index)) || next.has(variantLabel(variant)))) {
      setRangeTip('每个商品至少保留 1 个 SKU，不能全部删除');
      return;
    }
    setSkuDeletes(Array.from(next));
    setRangeStart('');
    setRangeEnd('');
    setRangeTip('');
  };

  const save = async () => {
    if (variants.length > 0 && deletedCount >= variants.length) {
      setError('每个商品至少保留 1 个 SKU，不能全部删除');
      return;
    }
    setSaving(true);
    setError('');
    try {
      const data = await ppRequest<{ draft: MarketingSkuDraft }>(
        productProcessingApiContext(),
        `${API_BASE}/drafts/${draft.id}`,
        {
          method: 'PATCH',
          body: {
            sku_name_edits: skuEdits,
            sku_name_deletes: skuDeletes,
          },
        },
      );
      onSaved(data.draft);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存 SKU 失败，请重试');
    } finally {
      setSaving(false);
    }
  };

  return createPortal(
    <div className="pm-sku-root">
      <div className="pm-sku-mask" onClick={onClose} />
      <aside className="pm-sku-drawer" role="dialog" aria-modal="true">
        <header className="pm-sku-head">
          <div>
            <h2 title={draft.title || '未命名商品'}>{draft.title || '未命名商品'}</h2>
            <p>
              共 {variants.length} 个 SKU · 已删除 <strong>{deletedCount}</strong> 个
            </p>
          </div>
          <button type="button" className="pm-sku-close" onClick={onClose} aria-label="关闭">
            ×
          </button>
        </header>

        <div className="pm-sku-body">
          <div className="pm-sku-tip">被删除的 SKU 不会进入本次精选处理；恢复后可重新参与。</div>
          <div className="pm-sku-range">
            <span>批量删除</span>
            <span>从第</span>
            <input
              type="number"
              min="1"
              value={rangeStart}
              onChange={(event) => setRangeStart(event.target.value)}
              placeholder="1"
              aria-label="起始序号"
            />
            <span>个到第</span>
            <input
              type="number"
              min="1"
              value={rangeEnd}
              onChange={(event) => setRangeEnd(event.target.value)}
              placeholder={orderedVariants.length ? String(orderedVariants.length) : '1'}
              aria-label="结束序号"
            />
            <span>个</span>
            <button type="button" onClick={applyRangeDelete} disabled={!orderedVariants.length}>
              删除该范围
            </button>
          </div>
          {rangeTip && <p className="pm-sku-range-tip">{rangeTip}</p>}
          {!variants.length && <p className="pm-sku-status">该草稿没有 SKU（单规格）。</p>}

          {orderedVariants.map((variant, position) => {
            const originalIndex = variants.indexOf(variant);
            const presentation = variantPresentation(variant, legacyTemuCurrency, fallbackImage);
            const isRemoved = isDeleted(variant, originalIndex);
            const key = variantKey(variant, originalIndex);
            const value =
              skuEdits[key] ??
              skuEdits[presentation.label] ??
              variant.display_name ??
              presentation.label;
            return (
              <section
                key={`${key}-${position}`}
                className={`pm-sku-item${isRemoved ? ' is-deleted' : ''}`}
              >
                <header>
                  <div>
                    <strong>SKU {position + 1}</strong>
                    <small>{variant.source_sku_id ?? '无货号'}</small>
                    {isRemoved && <em>已删除 · 已移至队尾</em>}
                  </div>
                  <button type="button" onClick={() => toggleDelete(variant, originalIndex)} disabled={!isRemoved && variants.length - deletedCount <= 1} title={!isRemoved && variants.length - deletedCount <= 1 ? '每个商品至少保留 1 个 SKU' : undefined}>
                    {isRemoved ? '恢复' : '删除'}
                  </button>
                </header>
                {!isRemoved && (
                  <div className="pm-sku-content">
                    {presentation.imageUrl ? (
                      <img
                        className="pm-sku-image"
                        src={presentation.imageUrl}
                        alt={`${presentation.label || `SKU ${position + 1}`} 规格图`}
                        referrerPolicy="no-referrer"
                      />
                    ) : (
                      <div className="pm-sku-image is-empty">无图</div>
                    )}
                    <div className="pm-sku-info">
                      <div className="pm-sku-attrs">
                        {presentation.attributes.map((attribute) => (
                          <span className="pm-sku-attr" key={`${attribute.name}-${attribute.value}`}>
                            <b>{attribute.name}</b>
                            <em>{attribute.value}</em>
                          </span>
                        ))}
                      </div>
                      <label className="pm-sku-name">
                        <span>组合名称</span>
                        <input
                          value={value}
                          onChange={(event) => changeValue(variant, originalIndex, event.target.value)}
                        />
                      </label>
                      <small>
                        {presentation.priceLabel} · 起订 {variant.min_order_quantity ?? '-'}
                      </small>
                    </div>
                  </div>
                )}
                {isRemoved && <p className="pm-sku-note">该 SKU 不会进入本次精选处理。</p>}
              </section>
            );
          })}
          {error && <p className="pm-sku-error">{error}</p>}
        </div>

        <footer className="pm-sku-foot">
          <span>
            已删除 {deletedCount} / {variants.length} 个 SKU
          </span>
          <button type="button" className="is-primary" onClick={() => void save()} disabled={saving || !variants.length || deletedCount >= variants.length} title={variants.length > 0 && deletedCount >= variants.length ? '每个商品至少保留 1 个 SKU，请先恢复一个' : undefined}>
            {saving ? '保存中…' : '保存'}
          </button>
        </footer>
      </aside>
    </div>,
    document.body,
  );
}
