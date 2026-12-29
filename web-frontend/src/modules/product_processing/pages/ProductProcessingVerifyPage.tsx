import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useChangePoller } from '../../../shared/hooks/useChangePoller';
import { SkuBatchManager } from '../components/SkuBatchManager';
import { ppRequest, type ApiContext } from '../api/client';
import { productProcessingApiContext } from '../api/context';
import { temuPublishApi } from '../../temu_publish/api/temuPublishApi';
import { type DraftCollectionBatch } from '../api/productProcessingApi';
import { variantPresentation } from '../data/skuPresentation';
import type {
  DraftSummary,
  DraftVariant,
  ProductProcessingOptions,
} from '../types';
import '../styles/ProductProcessingVerifyPage.css';
import { ProductDataImportBlock } from '../../product_data_management/components/ProductDataImportBlock';
import { BLOCK_COLLECT } from '../../product_data_management/api/productDataApi';

const API_BASE = '/api/product-processing';

type DraftEdit = {
  title: string;
  imageUrl: string;
  skuEdits: Record<string, string>;
  skuDeletes: string[];
};

type DeletedDraftBatch = {
  ids: number[];
  selectedIds: number[];
};

type Props = {
  onStartProcessing?: (
    draftIds: number[],
    options: ProductProcessingOptions,
    premiumDraftIds: number[],
    /** 本批次 SKU 总数：处理设置页开工前弹窗确认用。 */
    skuCount: number,
  ) => boolean;
  /** 空态 CTA：跳到「采集」页把商品入池 */
  onOpenCollection?: () => void;
  isActive?: boolean;
};

function api(): ApiContext {
  return productProcessingApiContext();
}

function batchChannelLabel(batch: DraftCollectionBatch): string {
  if (batch.collection_channel === 'shop_collection') return '整店采集';
  if (batch.collection_channel === 'plugin_capture') return '插件采集';
  if (batch.collection_channel === 'daily_selection') return '每日选品';
  // 草稿池点「直接上架」后的草稿：不跑 AI 处理，直接进成品库的「直链采集」
  if (batch.collection_channel === 'direct_link') return '直链采集';
  // 历史数据没有 collection_channel：按批次 ID 前缀启发式推断。
  if (batch.batch_id.startsWith('shop-')) return '整店采集';
  if (batch.batch_id.length > 20) return '每日选品';
  return '采集批次';
}

function batchDisplayName(batch: DraftCollectionBatch): string {
  if (batch.collection_channel) return batch.channel_name || batch.batch_id || '采集批次';
  return batch.channel_name || batch.batch_id || '历史未分组';
}

function formatBatchTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value || '—';
  return date.toLocaleString('zh-CN', { hour12: false });
}

function managementVariants(draft: DraftSummary): DraftVariant[] {
  const raw = draft.raw_payload || {};
  return Array.isArray(raw.source_variant_records_all)
    ? raw.source_variant_records_all
    : Array.isArray(raw.source_variant_records) ? raw.source_variant_records : [];
}

function initialDraftEdit(draft: DraftSummary): DraftEdit {
  const raw = draft.raw_payload || {};
  return {
    title: draft.title || raw.source_title || '',
    imageUrl: draft.image_url || raw.main_image_url || '',
    skuEdits: { ...(raw.sku_name_edits || {}) },
    skuDeletes: [...(raw.sku_name_deletes || [])],
  };
}

function draftDirty(draft: DraftSummary, edits: Record<number, DraftEdit>): boolean {
  const edit = edits[draft.id];
  if (!edit) return false;
  const saved = initialDraftEdit(draft);
  const savedDeletes = new Set(saved.skuDeletes);
  const deletes = new Set(edit.skuDeletes);
  const keys = Object.keys(edit.skuEdits);
  return (
    edit.title !== saved.title ||
    edit.imageUrl !== saved.imageUrl ||
    keys.length !== Object.keys(saved.skuEdits).length ||
    keys.some((key) => edit.skuEdits[key] !== saved.skuEdits[key]) ||
    deletes.size !== savedDeletes.size ||
    [...deletes].some((key) => !savedDeletes.has(key))
  );
}

function mergeSavedDraft(draft: DraftSummary, saved: DraftSummary): DraftSummary {
  return { ...draft, ...saved, raw_payload: { ...draft.raw_payload, ...saved.raw_payload } };
}

function effectiveVariants(draft: DraftSummary, deletes: string[]): DraftVariant[] {
  const raw = draft.raw_payload || {};
  const variants: DraftVariant[] = Array.isArray(raw.source_variant_records) ? raw.source_variant_records : [];
  const deleted = new Set(deletes);
  const savedDeletes = new Set<string>(raw.sku_name_deletes || []);
  const managementIndices = managementVariants(draft)
    .map((variant, index) => ({ variant, index }))
    .filter(({ variant, index }) => {
      const label = Object.values(variant.attributes || {}).join('/');
      return !savedDeletes.has(String(variant.sku_id || variant.source_sku_id || label || index)) && !savedDeletes.has(label);
    })
    .map(({ index }) => index);
  return variants.filter((variant, index) => {
    const label = Object.values(variant.attributes || {}).join('/');
    const managementIndex = Array.isArray(raw.source_variant_records_all) ? managementIndices[index] ?? index : index;
    const key = String(variant.sku_id || variant.source_sku_id || label || managementIndex);
    return !deleted.has(key) && !deleted.has(label);
  });
}

export function ProductProcessingVerifyPage({ onStartProcessing, onOpenCollection, isActive = true }: Props) {
  const ctx = api();
  const [options, setOptions] = useState<ProductProcessingOptions>({
    targetSite: 'US',
    targetLanguage: 'en',
    maxProducts: 0,
    processingScope: ['title', 'details', 'product_dimensions', 'four_grid', 'detail_images', 'qualification'],
    qualificationMode: 'standard',
    includeProductVideo: false,
    skipDuplicates: false,
    ipCheck: true,
    maxParallelDrafts: 8,
    // 失败项自动重跑默认关闭：重跑会再次调用 AI 生图并计费，交给用户显式开启。
    autoRepull: false,
    // 尺寸图自动烧制默认关闭：烧制会额外占用 AI/本地渲染时间，交给用户按品类显式开启。
    dimensionCard: false,
    // 场景风格默认花哨：花艺/礼赠/丝绒/镜面背景出片更有质感，需要克制时再切极简或生活。
    sceneStyle: 'ornate',
    // 麻将专业模式默认关闭：只对麻将/牌类商品生效。
    mahjongMode: false,
    // 麻将出图方式默认 AI；切 3D 需要本机装有 Blender。
    mahjongRender: 'ai',
  });
  const [drafts, setDrafts] = useState<DraftSummary[]>([]);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  // 正在保存「精小品」手动标注的草稿 id：避免重复点击重复 PATCH。
  const [precisionBusyIds, setPrecisionBusyIds] = useState<Set<number>>(new Set());
  const [expandedId, setExpandedId] = useState<number | null>(null);
  // SKU 管理抽屉：当前正在管理的草稿 id（null 表示关闭）
  const [skuDrawerDraftId, setSkuDrawerDraftId] = useState<number | null>(null);
  // SKU 管理抽屉：按序号范围批量删除（从第几个到第几个结束）
  const [skuRangeStart, setSkuRangeStart] = useState('');
  const [skuRangeEnd, setSkuRangeEnd] = useState('');
  const [skuRangeTip, setSkuRangeTip] = useState('');
  // 批量管理 SKU：跨商品按条件筛选后批量删除/保留
  const [skuBatchOpen, setSkuBatchOpen] = useState(false);
  const [edits, setEdits] = useState<Record<number, DraftEdit>>({});
  const [loading, setLoading] = useState(false);
  // 草稿列表自身的加载态：与「开始处理/删除/保存」的 loading 分开，轮询静默刷新时
  // 不置位，避免空列表在每次自动刷新时闪回「正在拉取新数据中」。
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [page, setPage] = useState(1);
  const [jumpPage, setJumpPage] = useState('');
  // 单页展示数量：10 / 30 / 50 / 100
  const [pageSize, setPageSize] = useState(10);
  const [searchTerm, setSearchTerm] = useState('');
  // SKU 数量筛选：0 = 全部，否则为最大变种数（少于 N）
  const [skuCountFilter, setSkuCountFilter] = useState(0);
  const [deletedBatch, setDeletedBatch] = useState<DeletedDraftBatch | null>(null);
  // 采集批次管理：批次列表（按来源分组）、选中删除、当前筛选批次
  const [draftBatches, setDraftBatches] = useState<DraftCollectionBatch[]>([]);
  const [selectedBatchIds, setSelectedBatchIds] = useState<Set<string>>(new Set());
  const [activeBatchId, setActiveBatchId] = useState<string | null>(null);
  const [batchesOpen, setBatchesOpen] = useState(false);
  // 工具栏次要操作收纳抽屉：「更多操作」（全选/采集批次/批量 SKU/删除/刷新）
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);
  const [batchBusy, setBatchBusy] = useState(false);
  // 批次面板自身的加载态：打开/刷新批次不再“静默等待”，避免看起来像卡死。
  const [batchesLoading, setBatchesLoading] = useState(false);
  // 批次列表是否还有更多（后端 limit 上限 200，超出时提示，避免以为“只有这么多”）
  const [batchesHasMore, setBatchesHasMore] = useState(false);
  const draftListRef = useRef<HTMLDivElement>(null);
  // 首次挂载已由下面的初始化 effect 拉过列表，避免 activeBatchId 的 effect 再拉一次 500 条。
  const batchFilterMountedRef = useRef(false);

  useEffect(() => {
    if (isActive) return;
    setSkuDrawerDraftId(null);
    setSkuBatchOpen(false);
    setMoreOpen(false);
  }, [isActive]);

  // 点「更多操作」以外的区域 / 按 Esc 收起抽屉
  useEffect(() => {
    if (!moreOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!moreRef.current?.contains(event.target as Node)) setMoreOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMoreOpen(false);
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [moreOpen]);

  const dirtyCount = useMemo(
    () => drafts.filter((d) => draftDirty(d, edits)).length,
    [drafts, edits]
  );
  // 草稿池只保留未处理项：处理完成的草稿自动从列表消失（processed），删除的不再展示。
  // 提交处理中的草稿（processing）同样隐藏，处理失败后回退 draft 会重新出现。
  // 失败/待确认的草稿保持 draft 状态，仍会显示，可勾选后重新处理。
  const selectableDrafts = useMemo(
    () => drafts.filter((d) => d.status !== 'deleted' && d.status !== 'processed' && d.status !== 'processing'),
    [drafts]
  );
  // 批量管理 SKU 的目标草稿：勾选且仍可处理的草稿
  const selectedDrafts = useMemo(
    () => drafts.filter((d) => selectedIds.has(d.id) && d.status !== 'deleted' && d.status !== 'processed' && d.status !== 'processing'),
    [drafts, selectedIds]
  );
  // SKU 原图可用性判断已移到「处理设置」页（点开始处理之后的页面）自动执行
  const filteredDrafts = useMemo(() => {
    const keyword = searchTerm.trim().toLowerCase();
    return selectableDrafts.filter((d) => {
      const raw = d.raw_payload || {};
      const variantCount = effectiveVariants(d, edits[d.id]?.skuDeletes ?? raw.sku_name_deletes ?? []).length;
      // SKU 数量筛选：少于 N 个变种
      if (skuCountFilter > 1 && variantCount >= skuCountFilter) return false;
      if (!keyword) return true;
      // 搜索框只按标题搜索
      return [d.title, d.product_name, raw.source_title]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(keyword));
    });
  }, [selectableDrafts, searchTerm, skuCountFilter, edits]);
  const totalDrafts = filteredDrafts.length;
  const totalPages = Math.max(1, Math.ceil(totalDrafts / pageSize));
  const pageStart = (page - 1) * pageSize;
  const pageDrafts = useMemo(
    () => filteredDrafts.slice(pageStart, pageStart + pageSize),
    [filteredDrafts, pageStart, pageSize]
  );

  // 勾选集合里被当前搜索/筛选条件隐藏的条数：这些草稿在列表上看不见，
  // 却会随「开始处理 / 删除选择」一起提交，必须在动作前显式提醒。
  const hiddenSelectedCount = useMemo(() => {
    if (!selectedIds.size) return 0;
    const visibleIds = new Set(filteredDrafts.map((draft) => draft.id));
    let hidden = 0;
    for (const id of selectedIds) if (!visibleIds.has(id)) hidden += 1;
    return hidden;
  }, [selectedIds, filteredDrafts]);

  // 有隐藏勾选时弹确认；无隐藏勾选直接放行（不改变原有操作习惯）
  const confirmHiddenSelection = (actionLabel: string): boolean => {
    if (!hiddenSelectedCount) return true;
    return window.confirm(
      `已勾选 ${selectedIds.size} 条草稿，其中 ${hiddenSelectedCount} 条不在当前筛选结果里（被搜索或筛选条件隐藏）。\n\n`
      + `「${actionLabel}」会把它们一并处理。是否继续？`,
    );
  };

  const notify = (ok: string) => { setMessage(ok); setError(''); };
  const fail = (err: unknown) => { setError(err instanceof Error ? err.message : String(err)); setMessage(''); };

  // 加入组合定制已收敛到「商品自定义组合」页，草稿池不再提供入口。
  // quiet=true 用于轮询等静默刷新：不动 listLoading，避免列表闪回加载态。
  const refresh = async (quiet = false) => {
    if (!quiet) { setListLoading(true); setListError(''); }
    try {
      const batchQuery = activeBatchId ? `&selection_run_id=${encodeURIComponent(activeBatchId)}` : '';
      const draftData = await ppRequest<{ drafts: DraftSummary[] }>(ctx, `${API_BASE}/drafts?view=summary&limit=500${batchQuery}`);
      const nextDrafts = draftData.drafts || [];
      setDrafts(nextDrafts);
      // 勾选只保留仍在本次加载结果里的草稿：切换批次、批次被清理/删除、或外部
      // 已提交处理时，残留的隐藏 id 不参与「已勾选」计数，也不会被「开始处理」一起提交。
      const visible = new Set(nextDrafts.map((draft) => draft.id));
      const prune = (prev: Set<number>) => {
        if (!prev.size) return prev;
        const kept = new Set<number>();
        for (const id of prev) if (visible.has(id)) kept.add(id);
        return kept.size === prev.size ? prev : kept;
      };
      setSelectedIds(prune);
      setListError('');
    } catch (err) {
      if (!quiet) setListError(err instanceof Error ? err.message : String(err));
      throw err;
    } finally {
      if (!quiet) setListLoading(false);
    }
  };

  const refreshBatches = async () => {
    setBatchesLoading(true);
    try {
      const data = await ppRequest<{ batches: DraftCollectionBatch[]; pagination?: { has_more?: boolean } }>(ctx, `${API_BASE}/draft-batches?limit=200`);
      const batches = data.batches || [];
      setDraftBatches(batches);
      setBatchesHasMore(Boolean(data.pagination?.has_more));
      if (activeBatchId && !batches.some((batch) => (batch.batch_id || '__unassigned__') === activeBatchId)) {
        setActiveBatchId(null);
      }
    } catch (err) {
      // 批次面板失败不影响草稿池主流程
      console.warn('draft batches refresh failed', err);
    } finally {
      setBatchesLoading(false);
    }
  };

  const toggleBatch = (batchId: string) => {
    setSelectedBatchIds((prev) => {
      const next = new Set(prev);
      if (next.has(batchId)) next.delete(batchId);
      else next.add(batchId);
      return next;
    });
  };

  const selectAllBatches = () => {
    setSelectedBatchIds(new Set(draftBatches.map((batch) => batch.batch_id || '__unassigned__')));
  };

  const deleteSelectedBatches = async () => {
    if (selectedBatchIds.size === 0) return;
    // 批次删除是不可逆的整批软删（草稿池的「撤回删除」只覆盖单条/勾选删除路径），
    // 且附近没有其他入口重复提示，所以这里必须二次确认。
    const confirmed = window.confirm(
      `确认删除选中的 ${selectedBatchIds.size} 个采集批次？\n\n`
      + '只会清理这些批次里「待处理」的草稿；已提交处理的草稿会保留。\n'
      + '该操作无法在页面上撤回。',
    );
    if (!confirmed) return;
    setBatchBusy(true);
    setError('');
    const batchIds = [...selectedBatchIds];
    try {
      let deleted = 0;
      for (const batchId of batchIds) {
        const result = await ppRequest<{ deleted_count: number }>(ctx, `${API_BASE}/draft-batches/${encodeURIComponent(batchId)}/delete`, { method: 'POST' });
        deleted += result.deleted_count || 0;
      }
      setSelectedBatchIds(new Set());
      if (activeBatchId && batchIds.includes(activeBatchId)) setActiveBatchId(null);
      setMessage(`已删除 ${batchIds.length} 个批次、共 ${deleted} 条草稿`);
      await refreshBatches();
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除批次失败');
    } finally {
      setBatchBusy(false);
    }
  };

  useEffect(() => {
    if (page > totalPages) setPage(totalPages);
  }, [page, totalPages]);

  useEffect(() => {
    draftListRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, [page]);

  useEffect(() => {
    refresh().catch(fail);
    refreshBatches();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 切换批次筛选后重拉草稿列表（批次面板点击行）。首次挂载跳过，避免与初始化重复请求。
  useEffect(() => {
    if (!batchFilterMountedRef.current) {
      batchFilterMountedRef.current = true;
      return;
    }
    refresh().catch(fail);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeBatchId]);

  // 容器级自动刷新：插件采集/每日选品确认入池/处理完成后，草稿池 revision 变化即静默重拉列表
  // （revision 指纹不变时不做无意义的全量刷新；仅页面可见时轮询，切走标签页自动暂停）
  // revision 请求必须带与列表相同的 X-Workspace-ID，否则指纹按 local 计算、与展示的 default 列表错位。
  useChangePoller({
    url: `${API_BASE}/drafts/revision`,
    headers: { "X-Workspace-ID": ctx.workspaceId },
    onChange: () => { refresh(true).catch(() => undefined); refreshBatches(); },
    // 页签隐藏保活：不判 isActive 的话切走后仍每 8s 打 revision 并全量重拉 500 条草稿。
    enabled: isActive,
  });

  const toggleDraft = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) { next.delete(id); }
      else if (next.size < 100) { next.add(id); }
      else { setError('一次最多处理 100 个草稿'); }
      return next;
    });
  };

  const selectAll = () => setSelectedIds(new Set(pageDrafts.slice(0, 100).map((d) => d.id)));
  const clearSelection = () => setSelectedIds(new Set());
  // 本页是否已全选：单按钮切换「全选本页 / 取消全选」
  const allPageSelected = pageDrafts.length > 0 && pageDrafts.every((d) => selectedIds.has(d.id));
  const toggleSelectAllPage = () => { if (allPageSelected) clearSelection(); else selectAll(); };

  // 草稿池手动标注：勾选后强制走精小品模式，主体识别不再自动判断。
  const togglePrecisionAnnotation = async (draft: DraftSummary) => {
    if (precisionBusyIds.has(draft.id)) return;
    const next = draft.precision_annotation === 'precision' ? '' : 'precision';
    setPrecisionBusyIds((prev) => new Set(prev).add(draft.id));
    setDrafts((prev) => prev.map((d) => (d.id === draft.id ? { ...d, precision_annotation: next } : d)));
    try {
      const saved = await ppRequest<{ draft: DraftSummary }>(ctx, `${API_BASE}/drafts/${draft.id}`, {
        method: 'PATCH',
        body: { precision_annotation: next },
      });
      setDrafts((prev) => prev.map((d) => (d.id === draft.id ? { ...d, ...saved.draft } : d)));
    } catch (err) {
      setDrafts((prev) => prev.map((d) => (d.id === draft.id ? { ...d, precision_annotation: draft.precision_annotation } : d)));
      setError(err instanceof Error ? err.message : '精小品标注保存失败');
    } finally {
      setPrecisionBusyIds((prev) => {
        const nextSet = new Set(prev);
        nextSet.delete(draft.id);
        return nextSet;
      });
    }
  };

  const beginEdit = (draft: DraftSummary) => {
    setExpandedId((current) => (current === draft.id ? null : draft.id));
    setEdits((prev) => {
      if (prev[draft.id]) return prev;
      return { ...prev, [draft.id]: initialDraftEdit(draft) };
    });
  };

  const saveOneDraft = async (draft: DraftSummary): Promise<DraftSummary | null> => {
    const edit = edits[draft.id];
    if (!edit || !draftDirty(draft, edits)) return null;
    const variants = managementVariants(draft);
    const deleted = new Set(edit.skuDeletes);
    if (variants.length > 0 && variants.every((variant, index) => {
      const label = Object.values(variant.attributes || {}).join('/');
      return deleted.has(String(variant.sku_id || variant.source_sku_id || label || index)) || deleted.has(label);
    })) throw new Error('每个商品至少保留 1 个 SKU，不能全部删除');
    const saved = await ppRequest<{ draft: DraftSummary }>(ctx, `${API_BASE}/drafts/${draft.id}`, { method: 'PATCH', body: { title: edit.title, image_url: edit.imageUrl, sku_name_edits: edit.skuEdits, sku_name_deletes: edit.skuDeletes } });
    return mergeSavedDraft(draft, saved.draft);
  };

  // 保存成功后原位合并更新草稿，保持列表相对顺序不变
  const applySavedDraft = (updated: DraftSummary) => {
    setDrafts((prev) => prev.map((d) => (d.id === updated.id ? mergeSavedDraft(d, updated) : d)));
    setEdits((prev) => { const next = { ...prev }; delete next[updated.id]; return next; });
  };

  // 编辑态存放完整目标集合，空集合代表恢复全部，不能再并入历史删除。
  const baseDeletes = (draftId: number): string[] => {
    const draft = drafts.find((d) => d.id === draftId);
    return edits[draftId]?.skuDeletes ?? draft?.raw_payload?.sku_name_deletes ?? [];
  };

  // SKU 字段全量保存；服务端返回的 active/all 和标记为新基准，标题/主图编辑保留。
  const saveSkuDeletes = async (draftId: number, deletes: string[]) => {
    const edit = edits[draftId];
    const body: Record<string, unknown> = { sku_name_deletes: deletes };
    if (edit) body.sku_name_edits = edit.skuEdits;
    const saved = await ppRequest<{ draft: DraftSummary }>(ctx, `${API_BASE}/drafts/${draftId}`, { method: 'PATCH', body });
    setDrafts((prev) => prev.map((draft) => draft.id === draftId ? mergeSavedDraft(draft, saved.draft) : draft));
    setEdits((prev) => {
      const cur = prev[draftId];
      if (!cur) return prev;
      const baseline = initialDraftEdit(saved.draft);
      return { ...prev, [draftId]: { ...cur, skuEdits: baseline.skuEdits, skuDeletes: baseline.skuDeletes } };
    });
  };

  const openSkuBatch = () => {
    if (!selectedIds.size) { setError('请先勾选草稿'); return; }
    setError('');
    setSkuBatchOpen(true);
  };

  const saveRow = async (draft: DraftSummary) => {
    setLoading(true);
    try {
      const saved = await saveOneDraft(draft);
      if (saved) {
        applySavedDraft(saved);
        notify('已保存该草稿修改');
      } else {
        notify('该行没有需要保存的修改');
      }
      return true;
    } catch (err) { fail(err); return false; } finally { setLoading(false); }
  };

  // 批量删除勾选草稿；单条删除时传入目标 id（targetIds），删除后同步从勾选集中移除
  const deleteSelected = async (targetIds?: Iterable<number>) => {
    const ids = targetIds ? Array.from(targetIds) : Array.from(selectedIds);
    if (!ids.length) return;
    // 单条删除（传入 targetIds）已有自己的确认弹窗，这里只拦批量路径
    if (!targetIds && !confirmHiddenSelection('删除选择')) return;
    setLoading(true);
    try {
      const result = await ppRequest<{ deleted_count: number; ids: number[] }>(ctx, `${API_BASE}/drafts/delete`, {
        body: { draft_ids: ids, delete_all: false },
      });
      const deletedIds = result.ids || [];
      if (!deletedIds.length) {
        notify('所选草稿已经不在草稿池中');
        return;
      }
      const deletedSet = new Set(deletedIds);
      setDeletedBatch({
        ids: deletedIds,
        selectedIds: Array.from(selectedIds).filter((id) => deletedSet.has(id)),
      });
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of deletedIds) next.delete(id);
        return next;
      });
      await refresh();
      notify(`已移除 ${deletedIds.length} 条草稿，再次点击该按钮可撤回`);
    } catch (err) { fail(err); } finally { setLoading(false); }
  };

  const undoDelete = async () => {
    if (!deletedBatch?.ids.length) return;
    const batch = deletedBatch;
    setLoading(true);
    try {
      const result = await ppRequest<{ restored_count: number; ids: number[] }>(ctx, `${API_BASE}/drafts/restore`, {
        body: { draft_ids: batch.ids },
      });
      const restoredIds = result.ids || [];
      const restoredSet = new Set(restoredIds);
      setDeletedBatch(null);
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of batch.selectedIds) {
          if (restoredSet.has(id) && next.size < 100) next.add(id);
        }
        return next;
      });
      await refresh();
      notify(`已撤回删除，恢复 ${restoredIds.length} 条草稿`);
    } catch (err) { fail(err); } finally { setLoading(false); }
  };

  // 「删除选择 / 撤回删除」合并为单个按钮：有勾选时删除，没有新勾选时再点一次即撤回上次删除。
  const canUndoDelete = !selectedIds.size && Boolean(deletedBatch);
  const handleDeleteOrUndo = () => {
    if (selectedIds.size) { void deleteSelected(); return; }
    if (deletedBatch) void undoDelete();
  };

  // 一键剔除敏感词商品：按采集入口维护的敏感词库匹配待处理草稿标题，后端软删后可撤回。
  const purgeSensitiveDrafts = async () => {
    if (!window.confirm(
      '将按「敏感词库」匹配草稿池中所有待处理商品的标题，剔除命中敏感词的草稿（不区分大小写）。\n\n'
      + '删除后可用「撤回删除」恢复。是否继续？',
    )) return;
    setLoading(true);
    try {
      const result = await ppRequest<{
        deleted_count: number;
        ids: number[];
        matched: Array<{ id: number; title: string; word: string }>;
        words: string[];
      }>(ctx, `${API_BASE}/drafts/purge-sensitive`, { method: 'POST' });
      const words = result.words || [];
      if (!words.length) {
        notify('敏感词库为空，请先在采集入口的「敏感词库」气泡中添加敏感词');
        return;
      }
      const deletedIds = result.ids || [];
      if (!deletedIds.length) {
        notify(`已按 ${words.length} 个敏感词检查，没有命中待处理草稿`);
        return;
      }
      const deletedSet = new Set(deletedIds);
      setDeletedBatch({
        ids: deletedIds,
        selectedIds: Array.from(selectedIds).filter((id) => deletedSet.has(id)),
      });
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of deletedIds) next.delete(id);
        return next;
      });
      await refresh();
      const hitWords = Array.from(new Set((result.matched || []).map((item) => item.word))).filter(Boolean);
      notify(`已剔除 ${deletedIds.length} 条含敏感词（${hitWords.join('、') || '敏感词'}）的草稿，可点「撤回删除」恢复`);
    } catch (err) { fail(err); } finally { setLoading(false); }
  };

  const handleProcess = async (preflightOnly = false) => {
    if (!selectedIds.size) { setError('请先勾选需要处理的草稿'); return; }
    if (!confirmHiddenSelection(preflightOnly ? '预检' : '开始处理')) return;
    const ids = Array.from(selectedIds);
    let processingDrafts = drafts;
    const dirtyTargets = drafts.filter((draft) => selectedIds.has(draft.id) && draftDirty(draft, edits));
    if (dirtyTargets.length) {
      setLoading(true);
      setMessage('');
      setError('');
      try {
        const updated: DraftSummary[] = [];
        for (const draft of dirtyTargets) {
          const saved = await saveOneDraft(draft);
          if (saved) updated.push(saved);
        }
        if (updated.length) {
          processingDrafts = drafts.map((draft) => updated.find((item) => item.id === draft.id) || draft);
          setDrafts((prev) => prev.map((draft) => updated.find((item) => item.id === draft.id) || draft));
          setEdits((prev) => {
            const next = { ...prev };
            for (const draft of dirtyTargets) delete next[draft.id];
            return next;
          });
        }
      } catch (err) {
        fail(err);
        setLoading(false);
        return;
      }
      setLoading(false);
    }
    const processOptions: ProductProcessingOptions = {
      ...options,
      ...(preflightOnly ? { preflightOnly: true } as Partial<ProductProcessingOptions> : {}),
    };
    // 本批次 SKU 总数：扣除已删除（已保存 + 未保存）的变种，单规格商品按 1 个 SKU 计。
    const skuCount = ids.reduce((sum, id) => {
      const draft = processingDrafts.find((item) => item.id === id);
      const remaining = draft ? effectiveVariants(draft, draft.raw_payload?.sku_name_deletes ?? []) : [];
      return sum + Math.max(1, remaining.length);
    }, 0);
    // 精品标记已从草稿池移除，不再向后端提交 premium_draft_ids。
    // ⚠️ 「精选处理」也不要走 4K 精品：2026-11-23 实测 doubao-seedream-5-0-flash
    // 对 4K 尺寸直接回 HTTP 400，整批会退化成源图兜底（预检不过）。画质提升
    // 走营销图 2K + 1600 画布，四宫格用标准 2K。
    const opened = onStartProcessing?.(ids, processOptions, [], skuCount);
    if (opened === false) return; // 任务面板未打开（如已达上限），草稿保持原样
    // 提交处理即让勾选草稿从池中消失：本地同步置 processing（后端同样置位），
    // 处理完成置 processed 保持隐藏，失败回退 draft 后会自动重新出现。
    setDrafts((prev) => prev.map((d) => (ids.includes(d.id) ? { ...d, status: 'processing' as const } : d)));
    setSelectedIds(new Set());
    setEdits((prev) => { const next = { ...prev }; for (const id of ids) delete next[id]; return next; });
  };

  // 「直接上架」：勾选草稿不做 AI 处理，标记成直链采集后直接出现在成品库。
  // 适用于本来就在平台上备好货的商品（无需重新生图）。
  const handleDirectPublish = async () => {
    if (!selectedIds.size) { setError('请先勾选需要直接上架的草稿'); return; }
    if (!confirmHiddenSelection('直接上架')) return;
    const confirmed = window.confirm(
      `确认把勾选的 ${selectedIds.size} 条草稿直接上架？\n\n`
      + '这些草稿不会经过 AI 处理，将带着采集到的原始图片和信息出现在「成品库 · 直链采集」里。',
    );
    if (!confirmed) return;
    const ids = Array.from(selectedIds);
    setLoading(true);
    setMessage('');
    setError('');
    try {
      // 行内改过标题/主图/SKU 的先落库，成品库读到的才是最新数据
      const dirtyTargets = drafts.filter((draft) => selectedIds.has(draft.id) && draftDirty(draft, edits));
      const updated: DraftSummary[] = [];
      for (const draft of dirtyTargets) {
        const saved = await saveOneDraft(draft);
        if (saved) updated.push(saved);
      }
      if (updated.length) {
        setDrafts((prev) => prev.map((draft) => updated.find((item) => item.id === draft.id) || draft));
        setEdits((prev) => {
          const next = { ...prev };
          for (const draft of dirtyTargets) delete next[draft.id];
          return next;
        });
      }
      const result = await ppRequest<{ marked: number[]; missing: number[] }>(
        ctx,
        `${API_BASE}/drafts/direct-publish`,
        { method: 'POST', body: { draft_ids: ids } },
      );
      const marked = (result.marked || []).length;
      const missing = (result.missing || []).length;
      // 成品库那边有 180s 的聚合缓存：清一下，切过去就能看到刚上架的商品
      if (marked) void temuPublishApi.invalidateDraftLibrary().catch(() => undefined);
      notify(
        `已上架 ${marked} 条草稿到成品库（直链采集）`
        + (missing ? `，${missing} 条草稿不存在或已删除，已跳过` : ''),
      );
      setSelectedIds(new Set());
      setEdits((prev) => { const next = { ...prev }; for (const id of ids) delete next[id]; return next; });
      await Promise.all([refresh(true), refreshBatches()]);
    } catch (err) {
      fail(err);
    } finally {
      setLoading(false);
    }
  };

  // 草稿池为空时整页纵向撑满内容区，把下方留白收进空态块里居中展示。
  const isPoolEmpty = totalDrafts === 0;
  return (
    <div className={`verify-page verify-pool-page${isPoolEmpty ? ' is-pool-empty' : ''}`}>
      <header className="verify-commandbar">
        <div className="verify-command-title">
          <h1>产品处理草稿池</h1>
          <p>采集先入池，默认只处理勾选草稿；暂停、确认与继续均以本地持久状态为准。</p>
        </div>
        <div className="verify-command-stats">
          <span><i className="iconfont icon-appstore" aria-hidden="true" /><strong>{selectableDrafts.length}</strong><em>待处理</em></span>
          <span><i className="iconfont icon-check-circle" aria-hidden="true" /><strong>{selectedIds.size}</strong><em>已勾选</em></span>
          <span><i className="iconfont icon-save" aria-hidden="true" /><strong>{dirtyCount}</strong><em>未保存</em></span>
        </div>
      </header>

      {(message || error) && (
        <div className={`verify-message ${error ? 'error' : ''}`}>{error || message}</div>
      )}

      <ProductDataImportBlock block={BLOCK_COLLECT} title="产品处理素材导入" isActive={isActive} />

      <section className={`verify-section${isPoolEmpty ? ' is-empty' : ''}`} ref={draftListRef}>
        <div className="verify-sticky-toolbar">
        <div className="verify-section-head">
          <h2><i className="iconfont icon-database" aria-hidden="true" />草稿池</h2>
          <div className="verify-actions">
            {/* 主操作常驻；其余低频操作收进「更多操作」抽屉，避免顶部一排按钮挤成小字 */}
            <button className="primary" onClick={() => handleProcess(false)} disabled={loading || !selectedIds.size}>{loading ? <><i className="app-spinner is-sm" aria-hidden="true" />处理中…</> : <><i className="iconfont icon-rocket" aria-hidden="true" />开始处理</>}</button>
            {/* 直链上架：平台上已备好货、无需重新生图的商品，跳过 AI 处理直接进成品库 */}
            <button
              className="verify-direct-publish"
              onClick={() => { void handleDirectPublish(); }}
              disabled={loading || !selectedIds.size}
              title="不经过 AI 处理，直接用采集到的原图和信息上架到成品库（直链采集）"
            >
              <i className="iconfont icon-upload" aria-hidden="true" />
              直接上架
            </button>
            <div className={`verify-actions-more${moreOpen ? ' is-open' : ''}`} ref={moreRef}>
              <button
                className={moreOpen ? 'is-active' : ''}
                onClick={() => setMoreOpen((value) => !value)}
                aria-expanded={moreOpen}
                aria-haspopup="menu"
                title="全选本页 / 采集批次 / 批量管理 SKU / 删除选择 / 刷新"
              >
                <i className="iconfont icon-setting" aria-hidden="true" />更多操作
                {selectedIds.size > 0 && <em className="verify-actions-more-badge">{selectedIds.size}</em>}
              </button>
              {moreOpen && (
                <div className="verify-actions-more-menu" role="menu">
                  <button type="button" role="menuitem" onClick={() => { toggleSelectAllPage(); setMoreOpen(false); }} disabled={!pageDrafts.length}><i className={`iconfont ${allPageSelected ? 'icon-close-circle' : 'icon-select'}`} aria-hidden="true" />{allPageSelected ? '取消全选本页' : '全选本页'}</button>
                  <button type="button" role="menuitem" className={batchesOpen ? 'is-active' : ''} onClick={() => { setMoreOpen(false); setBatchesOpen((value) => !value); if (!batchesOpen) refreshBatches(); }} disabled={batchBusy}><i className="iconfont icon-appstore" aria-hidden="true" />采集批次{draftBatches.length ? `（${draftBatches.length}）` : ''}</button>
                  <button type="button" role="menuitem" onClick={() => { setMoreOpen(false); openSkuBatch(); }} disabled={!selectedIds.size}><i className="iconfont icon-barcode" aria-hidden="true" />批量管理 SKU</button>
                  <button type="button" role="menuitem" onClick={() => { setMoreOpen(false); void purgeSensitiveDrafts(); }} disabled={loading || !selectableDrafts.length}><i className="iconfont icon-filter" aria-hidden="true" />一键剔除敏感词商品</button>
                  <button
                    type="button"
                    role="menuitem"
                    className={canUndoDelete ? 'undo-delete' : 'danger'}
                    onClick={() => { setMoreOpen(false); handleDeleteOrUndo(); }}
                    disabled={loading || (!selectedIds.size && !deletedBatch)}
                    title={canUndoDelete ? `恢复最近删除的 ${deletedBatch?.ids.length || 0} 条草稿` : '删除已勾选草稿'}
                  >
                    {loading ? <i className="app-spinner is-sm" aria-hidden="true" /> : canUndoDelete ? <span aria-hidden="true">↶</span> : <i className="iconfont icon-delete" aria-hidden="true" />}
                    {canUndoDelete ? `撤回删除（${deletedBatch?.ids.length || 0}）` : selectedIds.size ? `删除选择（${selectedIds.size}）` : '删除选择'}
                  </button>
                  <button type="button" role="menuitem" onClick={() => { setMoreOpen(false); refresh().catch(fail); }} disabled={loading}>{loading ? <i className="app-spinner is-sm" aria-hidden="true" /> : <i className="iconfont icon-sync" aria-hidden="true" />}刷新草稿池</button>
                </div>
              )}
            </div>
          </div>
        </div>

        <div className="verify-pool-toolbar">
          <div className="verify-pool-stats">
            <span><i className="iconfont icon-appstore" aria-hidden="true" />待处理 <strong>{selectableDrafts.length}</strong></span>
            <span className={hiddenSelectedCount ? 'is-hidden-selection' : ''}>
              <i className="iconfont icon-check-circle" aria-hidden="true" />已选 <strong>{selectedIds.size}</strong>
              {hiddenSelectedCount > 0 && <em>（{hiddenSelectedCount} 条被筛选隐藏）</em>}
            </span>
            <span><i className="iconfont icon-file-text" aria-hidden="true" />本页 <strong>{pageDrafts.length}</strong></span>
            {skuCountFilter > 1 && (
              <span><i className="iconfont icon-filter" aria-hidden="true" />筛选后 <strong>{totalDrafts}</strong></span>
            )}
            {dirtyCount > 0 && <span className="dirty"><i className="iconfont icon-save" aria-hidden="true" />未保存修改 <strong>{dirtyCount}</strong></span>}
          </div>
          <div className="verify-pool-search-wrap">
            <i className="iconfont icon-search" aria-hidden="true" />
            <input
              type="search"
              className="verify-pool-search"
              placeholder="搜索标题 / SKC / SKU / 来源..."
              value={searchTerm}
              onChange={(e) => { setSearchTerm(e.target.value); setPage(1); }}
            />
          </div>
          <div className="verify-pool-controls">
            <div className="verify-page-size">
              <i className="iconfont icon-appstore" aria-hidden="true" />
              <select
                className="verify-pool-select"
                value={pageSize}
                title="单页展示数量"
                onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); }}
              >
                <option value={10}>每页 10</option>
                <option value={30}>每页 30</option>
                <option value={50}>每页 50</option>
                <option value={100}>每页 100</option>
              </select>
            </div>
            <div className="verify-sku-filter">
              <i className="iconfont icon-filter" aria-hidden="true" />
              <select
                className="verify-pool-select"
                value={skuCountFilter}
                title="按 SKU（变种）数量筛选"
                onChange={(e) => { setSkuCountFilter(Number(e.target.value)); setPage(1); }}
              >
                <option value={0}>SKU 数量：全部</option>
                <option value={2}>小于 2 个</option>
                <option value={3}>小于 3 个</option>
                <option value={5}>小于 5 个</option>
                <option value={10}>小于 10 个</option>
              </select>
            </div>
          </div>
        </div>
        </div>

          {/* portal 到 body：workspace-tab-panel 的 fill-mode 动画会创建层叠上下文，
              把 fixed 抽屉的 z-index 锁在面板内，导致抽屉被 sticky 顶栏(z:18)盖住头部 */}
          {batchesOpen && createPortal(
            <>
              <div className="verify-batch-mask" onClick={() => setBatchesOpen(false)} />
              <div className="verify-batch-popover" role="dialog" aria-label="采集批次">
                <div className="verify-batch-popover-head">
                  <div><strong>采集批次</strong><span>{draftBatches.length} 个 · 按来源标注，超过 3 天的批次自动清理</span>{batchesLoading && <i className="app-spinner is-sm" aria-label="正在加载批次" />}</div>
                  <div className="verify-batch-actions">
                    <button type="button" onClick={selectAllBatches} disabled={batchBusy || !draftBatches.length}>全选批次</button>
                    <button type="button" className="is-danger" onClick={() => void deleteSelectedBatches()} disabled={batchBusy || selectedBatchIds.size === 0}>
                      {batchBusy ? <><i className="app-spinner is-sm" aria-hidden="true" />删除中…</> : `删除选中批次（${selectedBatchIds.size}）`}
                    </button>
                    {activeBatchId !== null && (
                      <button type="button" onClick={() => { setActiveBatchId(null); setPage(1); }}>查看全部草稿</button>
                    )}
                    <button type="button" onClick={() => setBatchesOpen(false)}>收起</button>
                  </div>
                </div>
                <div className="verify-batch-list">
                  {draftBatches.length === 0 && <p className="verify-batch-empty">暂无采集批次（每日选品/整店采集/插件采集入池后自动创建）。</p>}
                  {draftBatches.map((batch) => (
                    <div key={batch.batch_id || '__unassigned__'} className={`verify-batch-row ${activeBatchId === (batch.batch_id || '__unassigned__') ? 'is-active' : ''}`}>
                      <label className="verify-batch-check" title="选择此批次后可删除">
                        <input
                          type="checkbox"
                          checked={selectedBatchIds.has(batch.batch_id || '__unassigned__')}
                          onChange={() => toggleBatch(batch.batch_id || '__unassigned__')}
                        />
                      </label>
                      <button type="button" className="verify-batch-main" onClick={() => { setActiveBatchId((current) => (current === (batch.batch_id || '__unassigned__') ? null : (batch.batch_id || '__unassigned__'))); setPage(1); }}>
                        <span className="verify-batch-tags">
                          <em className={`is-channel-${batch.collection_channel || 'legacy'}`}>{batchChannelLabel(batch)}</em>
                          <em>{batch.platform === 'taobao' ? '淘宝 / 天猫' : batch.platform === '1688' ? '1688' : '来源待识别'}</em>
                        </span>
                        <span className="verify-batch-name">{batchDisplayName(batch)}</span>
                        <span className="verify-batch-meta"><strong>{batch.count}</strong> 条 · {formatBatchTime(batch.first_created_at)}</span>
                      </button>
                    </div>
                  ))}
                  {batchesHasMore && (
                    <p className="verify-batch-more">仅列出最近 200 个批次，更早的批次未显示（清空后剩余批次自动上浮）。</p>
                  )}
                </div>
                {activeBatchId !== null && (
                  <p className="verify-batch-active-note">
                    当前只显示「{activeBatchId === '__unassigned__'
                      ? '历史未分组'
                      : draftBatches.find((batch) => batch.batch_id === activeBatchId)?.channel_name
                        || draftBatches.find((batch) => batch.batch_id === activeBatchId)?.batch_id
                        || '该批次'}」批次的草稿，共 {totalDrafts} 条。
                  </p>
                )}
              </div>
            </>,
            document.body,
          )}

        {listLoading && isPoolEmpty && !listError && (
          <div className="verify-draft-list is-skeleton" aria-busy="true" aria-label="正在加载草稿">
            {Array.from({ length: 4 }).map((_, i) => (
              <article key={i} className="pool-card is-skeleton" aria-hidden="true">
                <div className="pool-card-body">
                  <span className="app-skeleton-line" style={{ width: 16, height: 16, borderRadius: 4 }} />
                  <div className="pool-thumb app-skeleton-line" style={{ width: 96, height: 96 }} />
                  <div className="pool-info">
                    <span className="app-skeleton-line" style={{ width: '52%', height: 14 }} />
                    <span className="app-skeleton-line" style={{ width: '78%' }} />
                    <span className="app-skeleton-line" style={{ width: '64%' }} />
                  </div>
                </div>
              </article>
            ))}
          </div>
        )}

        {isPoolEmpty && (!listLoading || Boolean(listError)) && (
          <div className={`verify-empty-state${listError ? ' is-error' : ''}`}>
            <span className={`verify-empty-icon${listLoading ? ' is-loading' : ''}`} aria-hidden="true">
              <i
                className={`iconfont ${
                  listError ? 'icon-warning-circle' : listLoading ? 'icon-sync' : selectableDrafts.length > 0 ? 'icon-search' : 'icon-appstore'
                }`}
              />
            </span>
            <strong className="verify-empty-title">
              {listError
                ? '草稿加载失败'
                : listLoading
                  ? '正在加载草稿…'
                  : selectableDrafts.length > 0
                    ? '没有匹配的草稿'
                    : '草稿池还是空的'}
            </strong>
            <p className="verify-empty-desc">
              {listError
                ? `${listError}（可点击右上方「刷新」重试）`
                : listLoading
                  ? '正在同步本地草稿池数据，请稍候。'
                  : selectableDrafts.length > 0
                    ? '当前搜索 / 筛选条件下没有结果，换个关键词或清空筛选再看看。'
                    : '从「采集」或「每日选品」把商品入池，再回到这里刷新，即可开始 AI 处理。'}
            </p>
            {!listLoading && (
              <div className="verify-empty-actions">
                {listError ? (
                  <button type="button" className="primary" onClick={() => refresh().catch(fail)} disabled={loading}>
                    {loading ? <i className="app-spinner is-sm" aria-hidden="true" /> : <i className="iconfont icon-sync" aria-hidden="true" />}重新加载
                  </button>
                ) : selectableDrafts.length > 0 ? (
                  <button
                    type="button"
                    onClick={() => { setSearchTerm(''); setSkuCountFilter(0); setPage(1); }}
                  >
                    <i className="iconfont icon-reload" aria-hidden="true" />清空筛选
                  </button>
                ) : (
                  <>
                    {onOpenCollection && (
                      <button type="button" className="primary" onClick={onOpenCollection}>
                        <i className="iconfont icon-appstore" aria-hidden="true" />去采集商品
                      </button>
                    )}
                    <button type="button" onClick={() => refresh().catch(fail)} disabled={loading}>
                      <i className="iconfont icon-sync" aria-hidden="true" />刷新草稿池
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
        )}
        <div className="verify-draft-list">
          {/* 刷新时不再压暗整页：只在列表顶部给一个小状态，列表保持可读。 */}
          {listLoading && !isPoolEmpty && !listError && (
            <div className="verify-draft-refreshing" role="status" aria-live="polite">
              <i className="app-spinner is-sm" aria-hidden="true" />
              <span>刷新中…</span>
            </div>
          )}
          {pageDrafts.map((draft) => {
            const raw = draft.raw_payload || {};
            const variants = effectiveVariants(draft, edits[draft.id]?.skuDeletes ?? raw.sku_name_deletes ?? []);
            const edit = edits[draft.id];
            const isExpanded = expandedId === draft.id;
            const imgUrl = draft.image_url || raw.main_image_url || '';
            const platform = raw.source_platform || raw.platform || 'manual';
            const selectionCriteria = raw.selection_criteria || {};
            const categoryPath = raw.category || raw.source_category_path || raw.category_path || selectionCriteria.category || '';
            const sourceUrl = raw.source_url || raw.product_link || '';
            const displayTitle = edit?.title || draft.title || raw.source_title || '未命名商品';
            const skcText = draft.skc || '-';
            const skuText = draft.sku || '-';
            const copy = (t: string) => { navigator.clipboard.writeText(t).catch(() => undefined); };
            const onSelect = () => toggleDraft(draft.id);
            const isSelected = selectedIds.has(draft.id);
            return (
              <article key={draft.id} className={`pool-card ${isSelected ? 'selected' : ''}`}>
                <div className="pool-card-body">
                  <label className="pool-check">
                    <input type="checkbox" checked={isSelected} onChange={onSelect} />
                  </label>
                  <div className="pool-thumb" onClick={onSelect}>
                    {imgUrl ? (
                      <img src={imgUrl} alt="" referrerPolicy="no-referrer" />
                    ) : (
                      <span>暂无主图</span>
                    )}
                    <span className="pool-thumb-overlay">上传/替换主图</span>
                  </div>
                  <div className="pool-info">
                    <div className="pool-title-row">
                      <strong title={displayTitle}>{displayTitle}</strong>
                      {isSelected && <span className="pool-selected-tag"><i className="iconfont icon-check" aria-hidden="true" />已选</span>}
                      <div className="pool-inline-acts">
                        <button className="btn-mini" onClick={() => copy(displayTitle)}><i className="iconfont icon-file-copy" aria-hidden="true" />复制</button>
                        <button className="btn-mini" onClick={() => beginEdit(draft)} title="修改后续 AI 处理优先参考的中文标题"><i className="iconfont icon-edit" aria-hidden="true" />{isExpanded ? '收起' : '编辑标题'}</button>
                        <button className="btn-mini danger" onClick={() => { if (window.confirm('确认删除该草稿？')) deleteSelected([draft.id]); }}><i className="iconfont icon-delete" aria-hidden="true" />删除</button>
                      </div>
                    </div>
                    <div className="pool-meta">
                      <span className="tag">{platform}</span>
                      <label className="pool-precision" title="勾选后该草稿强制走精小品模式，主体识别不再自动判断">
                        <input
                          type="checkbox"
                          checked={draft.precision_annotation === 'precision'}
                          disabled={precisionBusyIds.has(draft.id)}
                          onChange={() => void togglePrecisionAnnotation(draft)}
                        />
                        精小品
                      </label>
                      <span className="pool-source-link">
                        <span className="pool-link-label"><i className="iconfont icon-link" aria-hidden="true" />链接</span>
                        {sourceUrl ? (
                          <a href={sourceUrl} target="_blank" rel="noreferrer" title={sourceUrl}>{draft.source_ref || sourceUrl}</a>
                        ) : (
                          <span className="muted">{draft.source_ref || '-'}</span>
                        )}
                        {sourceUrl && <button className="btn-mini" onClick={() => copy(sourceUrl)}><i className="iconfont icon-link" aria-hidden="true" />复制链接</button>}
                      </span>
                    </div>
                    <div className="pool-sku-info">
                      <span className="pool-label"><i className="iconfont icon-barcode" aria-hidden="true" />SKU</span>
                      <span className="pool-value">
                        {variants.length > 0 ? (
                          <>
                            {variants.slice(0, 4).map((v, i) => {
                              const attrs = v.attributes || {};
                              const vals = Object.values(attrs).filter(Boolean);
                              const label = vals.length ? vals.join(' / ') : (v.display_name || '-');
                              return (<span key={i} className="sku-chip" title={label}>{label}</span>);
                            })}
                            {variants.length > 4 && (<span className="sku-chip more">+{variants.length - 4} 个变种</span>)}
                          </>
                        ) : (<span>单规格</span>)}
                      </span>
                      <div className="pool-inline-acts">
                        {managementVariants(draft).length > 0 && (
                          <button className="btn-mini" onClick={() => { if (!edits[draft.id]) beginEdit(draft); setSkuDrawerDraftId(draft.id); }}><i className="iconfont icon-eye" aria-hidden="true" />管理 SKU</button>
                        )}
                      </div>
                    </div>
                    <div className="pool-cat-info">
                      <span className="pool-label"><i className="iconfont icon-tags" aria-hidden="true" />类目</span>
                      <span className="pool-value">{categoryPath || '（参考）'}</span>
                      {categoryPath && <button className="btn-mini" onClick={() => copy(categoryPath)}><i className="iconfont icon-file-copy" aria-hidden="true" />复制</button>}
                    </div>
                    {draft.weight_label ? (
                      <div className="pool-cat-info pool-weight-info">
                        <span className="pool-label"><i className="iconfont icon-tags" aria-hidden="true" />重量</span>
                        <span className="pool-value"><span className="pool-weight-tag">{draft.weight_label}</span></span>
                      </div>
                    ) : null}
                    <div className="pool-extra">
                      {draft.cost != null && <span>成本 ¥{draft.cost}</span>}
                      {draft.declared_price != null && <span>申报 ¥{draft.declared_price}</span>}
                      {variants.length > 0 && <span>{variants.length} 个变种</span>}
                      {Array.isArray(raw.source_image_urls) && raw.source_image_urls.length > 0 && (<span>{raw.source_image_urls.length} 张来源图</span>)}
                      {draft.status === 'attention_required' && <span className="badge attn">需确认</span>}
                      {Array.isArray(raw.risk_tags) && raw.risk_tags.length > 0 && (<span className="badge risk">风险: {raw.risk_tags.join('、')}</span>)}
                    </div>
                  </div>
                </div>
                {isExpanded && edit && (
                  <div className="pool-edit-panel">
                    <div className="verify-editor-grid">
                      <label>中文参考标题
                        <input value={edit.title} placeholder="请输入准确的中文商品标题" onChange={(e) => setEdits((p) => ({ ...p, [draft.id]: { ...edit, title: e.target.value } }))} />
                        <small className="verify-title-reference-tip">后续 AI 识别、标题、详情与图片处理会优先参考此标题；开始处理时自动保存。</small>
                      </label>
                      <div className="verify-source-ref">
                        <span>来源</span>
                        <p>{draft.source_ref || raw.product_link || raw.source_url || '-'}</p>
                      </div>
                      <div className="verify-source-ref">
                        <span>主图</span>
                        <p>{imgUrl || '待补充'}</p>
                      </div>
                    </div>
                    {variants.length > 0 && (
                      <div className="verify-sku-summary">
                        <div className="verify-sku-summary-info">
                          <span><i className="iconfont icon-barcode" aria-hidden="true" /><strong>{variants.length}</strong> 个 SKU</span>
                          {edit.skuDeletes.length > 0 && <span className="dirty">已删除 <strong>{edit.skuDeletes.length}</strong></span>}
                          <span className="muted">点击「管理 SKU」在右侧弹窗中查看全部规格并批量删除</span>
                        </div>
                        <button className="btn-mini primary" onClick={() => setSkuDrawerDraftId(draft.id)}><i className="iconfont icon-eye" aria-hidden="true" />管理 SKU</button>
                      </div>
                    )}
                    <div className="verify-row-actions">
                      <button className="primary" onClick={() => saveRow(draft)} disabled={loading}>{loading ? <><i className="app-spinner is-sm" aria-hidden="true" />保存中…</> : '保存'}</button>
                    </div>
                  </div>
                )}
              </article>
            );
          })}
        </div>
        {totalDrafts > 0 && (
          <footer className="verify-pagination">
            <span>
              第 {pageStart + 1}-{Math.min(pageStart + pageDrafts.length, totalDrafts)} 条，共 {totalDrafts} 条
            </span>
            <div className="verify-pagination-pages">
              <button type="button" onClick={() => setPage(1)} disabled={page <= 1}>首页</button>
              <button type="button" onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={page <= 1}>上一页</button>
              {Array.from({ length: Math.min(totalPages, 7) }, (_, i) => {
                const start = Math.max(1, Math.min(page - 3, totalPages - 6));
                const pn = start + i;
                if (pn > totalPages) return null;
                return (<button key={pn} className={pn === page ? 'active' : ''} onClick={() => setPage(pn)}>{pn}</button>);
              })}
              <button type="button" onClick={() => setPage((p) => Math.min(totalPages, p + 1))} disabled={page >= totalPages}>下一页</button>
              <button type="button" onClick={() => setPage(totalPages)} disabled={page >= totalPages}>末页</button>
            </div>
            <span className="verify-pagination-jump">
              跳至
              <input
                type="number"
                min={1}
                max={totalPages}
                value={jumpPage}
                placeholder={String(page)}
                onChange={(e) => setJumpPage(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') { const n = parseInt(jumpPage, 10); if (n >= 1 && n <= totalPages) { setPage(n); setJumpPage(''); } } }}
              />
              页
            </span>
          </footer>
        )}
      </section>

      {skuDrawerDraftId !== null && (() => {
        const target = drafts.find((d) => d.id === skuDrawerDraftId);
        if (!target) return null;
        const raw = target.raw_payload || {};
        const variants = managementVariants(target);
        const edit = edits[target.id] ?? initialDraftEdit(target);
        const isDeleted = (variant: DraftVariant, skuId: string, label: string) =>
          edit.skuDeletes.includes(skuId) || edit.skuDeletes.includes(label);
        // 未删除保持原序在前，已删除自动置队尾，便于连续批量删除
        const orderedVariants = [...variants].sort((a, b) => {
          const attrsA = a.attributes || {};
          const labelA = Object.values(attrsA).join('/');
          const skuIdA = String(a.sku_id || a.source_sku_id || labelA || variants.indexOf(a));
          const attrsB = b.attributes || {};
          const labelB = Object.values(attrsB).join('/');
          const skuIdB = String(b.sku_id || b.source_sku_id || labelB || variants.indexOf(b));
          return (isDeleted(a, skuIdA, labelA) ? 1 : 0) - (isDeleted(b, skuIdB, labelB) ? 1 : 0);
        });
        const deletedCount = variants.filter((v, idx) => {
          const attrs = v.attributes || {};
          const label = Object.values(attrs).join('/');
          const skuId = String(v.sku_id || v.source_sku_id || label || idx);
          return isDeleted(v, skuId, label);
        }).length;
        const totalOrdered = orderedVariants.length;
        const applyRangeDelete = () => {
          const start = Number(skuRangeStart);
          const end = Number(skuRangeEnd);
          if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > totalOrdered) {
            setSkuRangeTip(`请输入有效范围（1-${totalOrdered}）`);
            return;
          }
          const nextDeletes = new Set(edit.skuDeletes);
          orderedVariants.slice(start - 1, end).forEach((variant) => {
            const label = Object.values(variant.attributes || {}).join('/');
            nextDeletes.add(String(variant.sku_id || variant.source_sku_id || label || variants.indexOf(variant)));
          });
          if (variants.every((variant) => {
            const label = Object.values(variant.attributes || {}).join('/');
            return nextDeletes.has(String(variant.sku_id || variant.source_sku_id || label || variants.indexOf(variant))) || nextDeletes.has(label);
          })) {
            setSkuRangeTip('每个商品至少保留 1 个 SKU，不能全部删除');
            return;
          }
          setSkuRangeStart('');
          setSkuRangeEnd('');
          setSkuRangeTip('');
          setEdits((prev) => {
            const cur = prev[target.id] ?? initialDraftEdit(target);
            return { ...prev, [target.id]: { ...cur, skuDeletes: Array.from(nextDeletes) } };
          });
        };
        const closeDrawer = () => {
          setSkuDrawerDraftId(null);
          setSkuRangeStart('');
          setSkuRangeEnd('');
          setSkuRangeTip('');
        };
        // portal 到 body：tab 面板 fill-mode 动画的层叠上下文会锁住 fixed 抽屉 z-index，被顶栏盖住
        return createPortal(
          <div className="verify-drawer-root">
            <div className="verify-drawer-mask" onClick={closeDrawer} />
            <aside className="verify-drawer">
              <header className="verify-drawer-head">
                <div>
                  <h2 title={target.title || raw.source_title || '未命名商品'}>
                    {target.title || raw.source_title || '未命名商品'}
                  </h2>
                  <p>共 {variants.length} 个 SKU · 已删除 <strong>{deletedCount}</strong> 个</p>
                </div>
                <button className="verify-drawer-close" onClick={closeDrawer} aria-label="关闭">×</button>
              </header>

              <div className="verify-drawer-body">
                <div className="verify-drawer-tip">
                  <i className="iconfont icon-infomation" aria-hidden="true" />
                  已删除的 SKU 会自动移动到列表末尾，便于连续批量删除；恢复后回到原位置。
                </div>
                <div className="verify-drawer-range">
                  <span>批量删除</span>
                  <span>从第</span>
                  <input type="number" min="1" value={skuRangeStart} onChange={(e) => setSkuRangeStart(e.target.value)} placeholder="1" aria-label="起始序号" />
                  <span>个到第</span>
                  <input type="number" min="1" value={skuRangeEnd} onChange={(e) => setSkuRangeEnd(e.target.value)} placeholder={totalOrdered > 0 ? String(totalOrdered) : '1'} aria-label="结束序号" />
                  <span>个</span>
                  <button onClick={applyRangeDelete} disabled={totalOrdered === 0}>删除该范围</button>
                </div>
                {skuRangeTip && <p className="verify-drawer-range-tip">{skuRangeTip}</p>}
                {variants.length === 0 && <p className="verify-drawer-status">该草稿没有 SKU（单规格）。</p>}
                {orderedVariants.map((variant, idx) => {
                  const sourcePlatform = String(raw.platform || raw.source_platform || '').toLowerCase();
                  const legacyTemuCurrency = sourcePlatform === 'temu'
                    ? String(raw.currency || raw.price_currency || '')
                    : '';
                  const presentation = variantPresentation(variant, legacyTemuCurrency, target.image_url || raw.image_url || raw.main_image_url || raw.source_image_urls?.[0]);
                  const label = presentation.label;
                  const skuId = String(variant.sku_id || variant.source_sku_id || label || variants.indexOf(variant));
                  const deleted = isDeleted(variant, skuId, label);
                  const value = edit.skuEdits[skuId] ?? edit.skuEdits[label] ?? variant.display_name ?? label;
                  const toggleDelete = () => setEdits((p) => {
                    const cur = p[target.id] ?? initialDraftEdit(target);
                    const s = new Set(cur.skuDeletes);
                    if (s.has(skuId) || s.has(label)) {
                      s.delete(skuId);
                      s.delete(label);
                    } else {
                      if (variants.length - deletedCount <= 1) return p;
                      s.add(skuId);
                    }
                    return { ...p, [target.id]: { ...cur, skuDeletes: Array.from(s) } };
                  });
                  const changeValue = (next: string) => setEdits((p) => {
                    const cur = p[target.id] ?? initialDraftEdit(target);
                    const key = skuId;
                    return { ...p, [target.id]: { ...cur, skuEdits: { ...cur.skuEdits, [key]: next } } };
                  });
                  return (
                    <section key={`${skuId}-${idx}`} className={`verify-drawer-sku ${deleted ? 'deleted' : ''}`}>
                      <header>
                        <div>
                          <strong>SKU {idx + 1}</strong>
                          <small>{variant.source_sku_id ?? '无货号'}</small>
                          {deleted && <em>已删除 · 已移至队尾</em>}
                        </div>
                        <button onClick={toggleDelete} disabled={!deleted && variants.length - deletedCount <= 1} title={!deleted && variants.length - deletedCount <= 1 ? '每个商品至少保留 1 个 SKU' : undefined}>{deleted ? '恢复' : '删除'}</button>
                      </header>
                      {!deleted ? (
                        <div className="verify-variant-layout">
                          {presentation.imageUrl ? (
                            <img
                              className="verify-sku-image"
                              src={presentation.imageUrl}
                              alt={`${label || `SKU ${idx + 1}`} 规格图`}
                              referrerPolicy="no-referrer"
                            />
                          ) : (
                            <div className="verify-sku-image-placeholder" aria-label="无规格图">无图</div>
                          )}
                          <div className="verify-variant-content">
                            <div className="verify-variant-attributes">
                              {presentation.attributes.map((attribute) => (
                                <span className="verify-variant-attribute" key={`${attribute.name}-${attribute.value}`}>
                                  <b>{attribute.name}</b>
                                  <em>{attribute.value}</em>
                                </span>
                              ))}
                            </div>
                            <div className="verify-variant-grid">
                              <label><span>组合名称</span>
                                <input value={value} onChange={(e) => changeValue(e.target.value)} />
                              </label>
                              <small>{presentation.priceLabel} · 起订 {variant.min_order_quantity ?? '-'}</small>
                            </div>
                          </div>
                        </div>
                      ) : (<p className="verify-sku-note">该 SKU 不会进入下次处理。</p>)}
                    </section>
                  );
                })}
              </div>

              <footer className="verify-drawer-foot">
                <span>已删除 {deletedCount} / {variants.length} 个 SKU</span>
                <button className="primary" onClick={async () => { if (await saveRow(target)) closeDrawer(); }} disabled={loading || (variants.length > 0 && deletedCount >= variants.length)} title={variants.length > 0 && deletedCount >= variants.length ? '每个商品至少保留 1 个 SKU，请先恢复一个' : undefined}>保存</button>
              </footer>
            </aside>
          </div>, document.body);
      })()}

      {skuBatchOpen && selectedDrafts.length > 0 && (
        <SkuBatchManager
          drafts={selectedDrafts}
          baseDeletes={baseDeletes}
          onSaveDeletes={saveSkuDeletes}
          onBatchSaved={() => { void refresh(); }}
          onClose={() => setSkuBatchOpen(false)}
        />
      )}

    </div>
  );
}

export default ProductProcessingVerifyPage;
