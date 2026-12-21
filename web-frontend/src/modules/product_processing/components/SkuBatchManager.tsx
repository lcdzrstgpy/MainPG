import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import type { DraftSummary, DraftVariant } from '../types';
import {
  EMPTY_SKU_FILTER,
  collectAttrNames,
  filterActive,
  matchSku,
  variantLabel,
  variantKey,
  type SkuFilterState,
} from '../utils/skuFilter';

type Props = {
  /** 勾选的目标草稿（draft 状态） */
  drafts: DraftSummary[];
  /** 每个草稿的完整目标删除集合（有编辑态时以编辑态为准） */
  baseDeletes: (draftId: number) => string[];
  /** 保存一个草稿的完整删除集合（后端为全量替换语义） */
  onSaveDeletes: (draftId: number, deletes: string[]) => Promise<void>;
  /** 全部保存完成后回调（页面用于刷新列表） */
  onBatchSaved?: () => void;
  onClose: () => void;
};

function draftVariants(draft: DraftSummary): DraftVariant[] {
  const raw = draft.raw_payload || {};
  return Array.isArray(raw.source_variant_records_all)
    ? raw.source_variant_records_all
    : Array.isArray(raw.source_variant_records) ? raw.source_variant_records : [];
}

function deleteToken(variant: DraftVariant, index = 0): string {
  return variantKey(variant) || String(index);
}

function variantDeleted(variant: DraftVariant, deletes: Set<string>, index = 0): boolean {
  const label = variantLabel(variant);
  return deletes.has(label) || deletes.has(deleteToken(variant, index));
}

function orderVariantsForDelete(variants: DraftVariant[], deletes: Set<string>): DraftVariant[] {
  return [...variants].sort((a, b) => Number(variantDeleted(a, deletes, variants.indexOf(a))) - Number(variantDeleted(b, deletes, variants.indexOf(b))));
}

/** 计算一个草稿应用动作后的新删除集合；返回 null 表示该商品跳过（无命中可保留）。 */
function nextDeletes(
  variants: DraftVariant[],
  hitLabels: Set<string>,
  base: Set<string>,
  mode: 'delete' | 'keep'
): string[] | null {
  const active = variants.filter((variant) => !variantDeleted(variant, base, variants.indexOf(variant)));
  if (active.length === 0) return null;
  if (mode === 'keep' && !active.some((variant) => hitLabels.has(deleteToken(variant, variants.indexOf(variant))))) return null;
  const next = new Set(base);
  const added: string[] = [];
  for (const variant of active) {
    const token = deleteToken(variant, variants.indexOf(variant));
    if (mode === 'delete' ? hitLabels.has(token) : !hitLabels.has(token)) {
      next.add(token);
      added.push(token);
    }
  }
  // 只撤回本次新增删除，不恢复历史删除；最终实际剩余数至少为 1。
  while (variants.every((variant) => variantDeleted(variant, next, variants.indexOf(variant))) && added.length > 0) {
    next.delete(added.pop()!);
  }
  return Array.from(next);
}

function nextRangeDeletes(
  variants: DraftVariant[],
  base: Set<string>,
  start: number,
  end: number
): string[] | null {
  const ordered = orderVariantsForDelete(variants, base);
  const targets = ordered.filter((_variant, index) => index + 1 >= start && index + 1 <= end);
  if (targets.length === 0 || variants.every((variant) => variantDeleted(variant, base, variants.indexOf(variant)))) return null;

  const next = new Set(base);
  const added: string[] = [];
  for (const variant of targets) {
    if (variantDeleted(variant, base, variants.indexOf(variant))) continue;
    const token = deleteToken(variant, variants.indexOf(variant));
    if (!next.has(token)) added.push(token);
    next.add(token);
  }

  while (variants.filter((variant) => !variantDeleted(variant, next, variants.indexOf(variant))).length < 1 && added.length > 0) {
    next.delete(added.pop()!);
  }
  return Array.from(next);
}

export function SkuBatchManager({ drafts, baseDeletes, onSaveDeletes, onBatchSaved, onClose }: Props) {
  const [filter, setFilter] = useState<SkuFilterState>(EMPTY_SKU_FILTER);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');
  const [rangeStart, setRangeStart] = useState('');
  const [rangeEnd, setRangeEnd] = useState('');
  const [rangeTip, setRangeTip] = useState('');

  const rows = useMemo(
    () =>
      drafts.map((draft) => {
        const variants = draftVariants(draft);
        const hitLabels = new Set(
          variants.filter((v) => matchSku(v, filter)).map((v) => deleteToken(v, variants.indexOf(v)))
        );
        return { draft, variants, hitLabels };
      }),
    [drafts, filter]
  );

  const attrNames = useMemo(() => collectAttrNames(rows.map((r) => r.variants)), [rows]);

  const hitCount = useMemo(() => rows.reduce((sum, r) => sum + r.hitLabels.size, 0), [rows]);
  const totalVariants = useMemo(() => rows.reduce((sum, r) => sum + r.variants.length, 0), [rows]);
  const maxVariantsPerDraft = useMemo(() => rows.reduce((max, r) => Math.max(max, r.variants.length), 0), [rows]);
  const active = filterActive(filter);

  // 范围删除的两个输入框预填成有效区间（1 → 单商品最多 SKU 数），
  // 否则用户打开面板只能看到灰色占位符，不知道能填什么。
  useEffect(() => {
    if (maxVariantsPerDraft <= 0) return;
    setRangeStart((current) => current || '1');
    setRangeEnd((current) => current || String(maxVariantsPerDraft));
  }, [maxVariantsPerDraft]);

  const run = async (mode: 'delete' | 'keep') => {
    if (!active || saving) return;
    const label = mode === 'delete' ? '删除命中的 SKU' : '仅保留命中的 SKU（删除其余）';
    if (!window.confirm(`确定执行「${label}」？共命中 ${hitCount} 个 SKU（涉及 ${rows.length} 个商品）。`)) return;
    setSaving(true);
    setNotice('');
    let saved = 0;
    let skipped = 0;
    let failed = '';
    try {
      for (const row of rows) {
        const next = nextDeletes(row.variants, row.hitLabels, new Set(baseDeletes(row.draft.id)), mode);
        if (next === null) { skipped += 1; continue; }
        try {
          await onSaveDeletes(row.draft.id, next);
          saved += 1;
        } catch (err) {
          failed = failed || (err instanceof Error ? err.message : String(err));
        }
      }
      setNotice(`已保存 ${saved} 个商品` + (skipped ? ` · 跳过 ${skipped} 个（无可保留命中）` : '') + (failed ? ` · 失败：${failed}` : ''));
      onBatchSaved?.();
    } finally {
      setSaving(false);
    }
  };

  const runRangeDelete = async () => {
    if (saving) return;
    const start = Number(rangeStart);
    const end = Number(rangeEnd);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > maxVariantsPerDraft) {
      setRangeTip(`请输入有效范围（1-${maxVariantsPerDraft}）`);
      return;
    }
    const matched = rows.reduce((sum, row) => sum + Math.max(0, Math.min(end, row.variants.length) - start + 1), 0);
    if (matched === 0) {
      setRangeTip('当前范围没有命中 SKU');
      return;
    }
    if (!window.confirm(`确定批量删除每个商品第 ${start} 到第 ${end} 个 SKU？共命中 ${matched} 个 SKU。`)) return;
    setSaving(true);
    setNotice('');
    setRangeTip('');
    let saved = 0;
    let skipped = 0;
    let failed = '';
    try {
      for (const row of rows) {
        const next = nextRangeDeletes(row.variants, new Set(baseDeletes(row.draft.id)), start, end);
        if (next === null) { skipped += 1; continue; }
        try {
          await onSaveDeletes(row.draft.id, next);
          saved += 1;
        } catch (err) {
          failed = failed || (err instanceof Error ? err.message : String(err));
        }
      }
      setRangeStart('');
      setRangeEnd('');
      setNotice(`已按范围保存 ${saved} 个商品` + (skipped ? ` · 跳过 ${skipped} 个（范围无命中）` : '') + (failed ? ` · 失败：${failed}` : ''));
      onBatchSaved?.();
    } finally {
      setSaving(false);
    }
  };

  // portal 到 body：tab 面板 fill-mode 动画的层叠上下文会锁住 fixed 抽屉 z-index，被顶栏盖住
  return createPortal(
    <div className="verify-drawer-root">
      <div className="verify-drawer-mask" onClick={onClose} />
      <section className="sku-batch-panel" role="dialog" aria-modal="true" aria-label="批量管理 SKU">
        <header className="sku-batch-head">
          <div>
            <h2>批量管理 SKU</h2>
            <p>对 {drafts.length} 个商品 · 共 {totalVariants} 个 SKU 按条件筛选后批量删除或保留。</p>
          </div>
          <button className="verify-drawer-close" onClick={onClose} aria-label="关闭">×</button>
        </header>

        <div className="sku-batch-body">
          <div className="sku-batch-filters">
            <label>
              <span>属性名</span>
              <select
                value={filter.attrName}
                onChange={(e) => setFilter((f) => ({ ...f, attrName: e.target.value }))}
              >
                <option value="">任意属性</option>
                {attrNames.map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
            <label>
              <span>属性值包含</span>
              <input
                placeholder={filter.attrName ? `如：白 / L / 30*20` : '先选择属性名'}
                value={filter.attrValue}
                disabled={!filter.attrName}
                onChange={(e) => setFilter((f) => ({ ...f, attrValue: e.target.value }))}
              />
            </label>
            <label>
              <span>全局搜索</span>
              <input
                placeholder="在所有属性值/显示名中匹配，可与上方叠加"
                value={filter.global}
                onChange={(e) => setFilter((f) => ({ ...f, global: e.target.value }))}
              />
            </label>
            <button
              type="button"
              className="btn-mini"
              onClick={() => setFilter(EMPTY_SKU_FILTER)}
              disabled={!active}
            >清空条件</button>
          </div>

          <div className="sku-batch-range">
            <span>批量删除</span>
            <span>从第</span>
            <input type="number" min="1" value={rangeStart} onChange={(e) => setRangeStart(e.target.value)} placeholder="1" aria-label="批量起始序号" />
            <span>个到第</span>
            <input type="number" min="1" value={rangeEnd} onChange={(e) => setRangeEnd(e.target.value)} placeholder={maxVariantsPerDraft > 0 ? String(maxVariantsPerDraft) : '1'} aria-label="批量结束序号" />
            <span>个</span>
            <button type="button" onClick={() => void runRangeDelete()} disabled={saving || maxVariantsPerDraft === 0}>删除该范围</button>
          </div>
          {rangeTip && <p className="sku-batch-range-tip">{rangeTip}</p>}

          <div className="sku-batch-summary">
            {active
              ? <>当前命中 <strong>{hitCount}</strong> 个 SKU（{rows.length} 个商品）</>
              : '未设置筛选条件：下方已列出全部 SKU，可直接用上方按序号范围删除，或先设条件再做批量删除/保留。'}
          </div>

          <div className="sku-batch-preview">
            {rows.map((row) => {
              const base = new Set(baseDeletes(row.draft.id));
              const afterDelete = nextDeletes(row.variants, row.hitLabels, base, 'delete');
              const afterKeep = nextDeletes(row.variants, row.hitLabels, base, 'keep');
              const remainingOnDelete = row.variants.filter((variant) => !variantDeleted(variant, new Set(afterDelete ?? base), row.variants.indexOf(variant))).length;
              const remainingOnKeep = afterKeep ? row.variants.filter((variant) => !variantDeleted(variant, new Set(afterKeep), row.variants.indexOf(variant))).length : 0;
              const title = row.draft.title || row.draft.product_name || row.draft.source_ref || '未命名商品';
              const titleStr = (row.variants.find((v) => v.attributes && Object.keys(v.attributes).length)?.display_name) || '';
              return (
                <section key={row.draft.id} className="sku-batch-draft">
                  <header>
                    <div>
                      <strong title={String(title)}>{String(title).slice(0, 60)}</strong>
                      {titleStr && <small>{titleStr}</small>}
                    </div>
                    <span>
                      {active
                        ? <>命中 <b>{row.hitLabels.size}</b> / {row.variants.length}</>
                        : <>共 <b>{row.variants.length}</b> 个 SKU</>}
                    </span>
                  </header>
                  {row.hitLabels.size > 0 && (
                    <div className="sku-batch-chips">
                      {row.variants.filter((variant) => row.hitLabels.has(deleteToken(variant, row.variants.indexOf(variant)))).map((variant) => <span key={deleteToken(variant, row.variants.indexOf(variant))} title={variantLabel(variant)}>{variantLabel(variant) || deleteToken(variant, row.variants.indexOf(variant))}</span>)}
                    </div>
                  )}
                  {active && (
                    <p className="sku-batch-remaining">
                      删除命中后剩 <b>{remainingOnDelete}</b> 个 · 仅保留命中后剩 <b>{remainingOnKeep}</b> 个
                      {remainingOnKeep === 0 && <em>（无可保留，将跳过）</em>}
                    </p>
                  )}
                </section>
              );
            })}
          </div>

          {notice && <div className="verify-message">{notice}</div>}
        </div>

        <footer className="sku-batch-foot">
          <button type="button" onClick={onClose} disabled={saving}>关闭</button>
          <button
            type="button"
            className="danger"
            onClick={() => void run('delete')}
            disabled={!active || saving}
            title={!active ? '请先设置筛选条件' : undefined}
          >删除命中{active ? `（${hitCount}）` : ''}</button>
          <button
            type="button"
            className="primary"
            onClick={() => void run('keep')}
            disabled={!active || saving}
            title={!active ? '请先设置筛选条件' : undefined}
          >仅保留命中（删除其余）</button>
        </footer>
      </section>
    </div>,
    document.body,
  );
}
