import { useEffect, useMemo, useRef, useState } from 'react';

import { ppRequest, type ApiContext } from '../api/client';
import { productProcessingApiContext } from '../api/context';
import { checkDraftSkuAvailability, type DraftCollectionBatch } from '../api/productProcessingApi';
import { MarketingSkuDrawer, type MarketingSkuDraft } from '../components/MarketingSkuDrawer';
import type { DraftSkuAvailabilityItem, DraftVariant } from '../types';
import { REDRAW_CREDITS_PER_GROUP, REDRAW_GROUP_SIZE } from '../utils/skuRedraw';
import { variantKey, variantLabel } from '../utils/skuFilter';
import './ProductMarketingPage.css';
import { ProductDataImportBlock } from '../../product_data_management/components/ProductDataImportBlock';
import { BLOCK_COLLECT } from '../../product_data_management/api/productDataApi';
import { normalizeCdnImageUrl } from '../utils/cdnImage';

/**
 * 精选处理（独立板块 · 独立界面）。
 *
 * 与 AI 处理的刻意差异（2026-11-23 用户要求「UI 全都不一样」）：
 * - 视觉：墨黑金主题、大画廊卡片，不用 AI 处理的 commandbar + 表格行；
 * - 结构：左「商品画廊」右「粘性设置面板」，一屏内完成选品和配置；
 * - 流程：本页直接提交精选任务，成功后跳到任务详情（进度/预检与 AI 处理共用）。
 *
 * 多方案（2026-11-26）：一批商品常常要用不同版式/画质出图，原来只能全选套一套
 * 配置、提交后重新挑。现在右栏维护方案 A/B/C，每个商品归属一个方案；提交时按
 * 方案逐个调用 /drafts/process（后端配置是批次级），每个方案各创建一个任务。
 *
 * 原图版式分析是内部能力：出图前自动拆解轮播/详情图的版式（只借结构，
 * 不复用原图像素、文案和 logo），不在界面上单独暴露。
 */

const API_BASE = '/api/product-processing';
const SCHEMES_STORAGE_KEY = 'pp.marketing.schemes.v1';
const SCHEME_KEYS = ['A', 'B', 'C'] as const;
const MAX_SCHEMES = SCHEME_KEYS.length;
const MAX_MARKETING_PRODUCTS = 50;
const PAGE_SIZES = [25, 50, 100] as const;

// SKU 规格图可用性检测按批提交（与 AI 处理设置页一致）：10 条一批，逐批推进进度。
const SKU_CHECK_BATCH_SIZE = 10;

type SchemeKey = (typeof SCHEME_KEYS)[number];
type SiteCode = 'US' | 'MX';
type ImageTier = 'standard' | 'highest';
type TemplateKey =
  | 'set_scene'
  | 'set_family'
  | 'set_lineup'
  | 'set_cards'
  | 'set_value'
  | 'set_flow'
  | 'infographic_hero'
  | 'infographic_details'
  | 'headline_hero'
  | 'feature_cards'
  | 'material_macro';

const SINGLE_TEMPLATES: Array<{ key: TemplateKey; label: string; hint: string }> = [
  { key: 'infographic_hero', label: '卖点焦点', hint: '场景融合、干净影棚、上标题大主体三种结构按商品轮换；强调色跟随商品，底部展示可靠部位特写' },
  { key: 'infographic_details', label: '真实使用', hint: '满幅真实使用照片，配简短标题和一句场景说明' },
  { key: 'headline_hero', label: '影棚主视觉', hint: '完整商品大主体 + 一句短标题，干净影棚背景，不放小卡片' },
  { key: 'feature_cards', label: '细节标注', hint: '大幅完整商品图 + 1–4 个准确编号和对应局部特写；不可靠就少展示' },
  { key: 'material_macro', label: '材质工艺', hint: '以原图真实材质证据为参考，AI 生成微距质感主图并配 1–3 个材质工艺标签；无可靠纹理时不出图' },
];

// 套装专属版式：按套装买家的 5 个问题各司其职，与单件版式完全分开；
// 依赖本地合成 hero 的件数据，只在套装模式提供。
const SET_TEMPLATES: Array<{ key: TemplateKey; label: string; hint: string }> = [
  { key: 'set_scene', label: '场景实拍', hint: '套装在真实环境里使用（最重要的一张，想买感）' },
  { key: 'set_family', label: '全家福', hint: '所有件 + 主件主导 + N-PIECE SET 角标（里面有什么）' },
  { key: 'set_lineup', label: '套装清单', hint: 'What\'s in the box：编号引线 + 件名（具体都有啥）' },
  { key: 'set_cards', label: '件件一卡', hint: '每件一格：抠图 + 件名 + 卖点（每件干什么）' },
  { key: 'set_value', label: '组合价值', hint: '一单配齐 vs 东拼西凑对比（为什么一起买）' },
  { key: 'set_flow', label: '协同流程', hint: '件件各司其职的步骤带（怎么配合用）' },
];

const TEMPLATE_KEYS = new Set<string>([...SINGLE_TEMPLATES, ...SET_TEMPLATES].map((item) => item.key));
const DEFAULT_TEMPLATES: TemplateKey[] = ['infographic_hero', 'infographic_details'];
const DEFAULT_SET_TEMPLATES: TemplateKey[] = ['set_scene', 'set_family', 'set_lineup', 'set_cards', 'set_value'];

/** 单件最多 4 个版式（含可选材质微距）；套装要讲故事，放开到 6 个。 */
function templateLimitForMode(mode?: 'single' | 'set'): number {
  return mode === 'set' ? 6 : 4;
}

function templatesForMode(mode?: 'single' | 'set'): Array<{ key: TemplateKey; label: string; hint: string }> {
  return mode === 'set' ? SET_TEMPLATES : SINGLE_TEMPLATES;
}

function defaultTemplatesForMode(mode?: 'single' | 'set'): TemplateKey[] {
  return [...(mode === 'set' ? DEFAULT_SET_TEMPLATES : DEFAULT_TEMPLATES)];
}

type StyleTemplate = 'auto' | 'bright' | 'dark' | 'white' | 'lifestyle';

/** 共通模板：不按品类写死亮暗；auto 默认明亮影棚，暗色只在显式选「暗色质感」时用。 */
const STYLE_TEMPLATES: Array<{ key: StyleTemplate; label: string; hint: string }> = [
  { key: 'auto', label: '自动（推荐）', hint: '默认明亮影棚，不出暗黑环境图' },
  { key: 'bright', label: '明亮影棚', hint: '暖白背景、柔光，工具也能用' },
  { key: 'dark', label: '暗色质感', hint: '深灰黑背景、轮廓光' },
  { key: 'white', label: '纯白极简', hint: '纯白无缝背景，干净上架风' },
  { key: 'lifestyle', label: '生活场景', hint: '真实居家/桌面环境' },
];

const STYLE_TEMPLATE_KEYS = new Set<string>(STYLE_TEMPLATES.map((item) => item.key));

type Scheme = {
  key: SchemeKey;
  site: SiteCode;
  templates: TemplateKey[];
  imageTier: ImageTier;
  styleTemplate: StyleTemplate;
  /** 用户填写的「重要信息」：进英文文案；场景/氛围影响画面，不画字。 */
  keyInfo: string;
};

type Props = {
  onOpenTask?: (taskId: number) => void;
  onOpenCollection?: () => void;
  isActive?: boolean;
  /** 出图模式：single=单件（默认）；set=套装（多件套：强制数件数 + 本地合成 hero）。 */
  mode?: 'single' | 'set';
};

type PoolDraft = {
  id: number;
  title: string;
  product_name?: string;
  image_url: string;
  status?: string;
  source_type?: string;
  selection_run_id?: string | null;
  batch_display_name?: string;
  cost?: number | null;
  declared_price?: number | null;
  created_at?: string;
  raw_payload?: {
    price?: string | number;
    currency?: string;
    source_title?: string;
    category?: string;
    product_link?: string;
    source_url?: string;
    platform?: string;
    source_platform?: string;
    price_currency?: string;
    image_url?: string;
    main_image_url?: string;
    source_image_urls?: string[];
    source_variant_records?: DraftVariant[];
    sku_name_edits?: Record<string, string>;
    sku_name_deletes?: string[];
  } | null;
};

type SourceFilter = 'all' | 'onebound_api' | 'web_manual_capture' | 'other';
type SortKey = 'latest' | 'oldest' | 'price_asc' | 'price_desc';

type SubmitResult = {
  key: SchemeKey;
  count: number;
  taskId?: number;
  error?: string;
};

type SubmitResponse = { task_id: number; message?: string };

function defaultScheme(key: SchemeKey, mode?: 'single' | 'set'): Scheme {
  return {
    key,
    site: 'US',
    templates: defaultTemplatesForMode(mode),
    imageTier: 'highest',
    styleTemplate: 'auto',
    keyInfo: '',
  };
}

/** 本地记忆只存方案配置：商品选择、筛选、页码都不持久化，避免恢复出陈旧草稿。 */
function sanitizeScheme(raw: unknown, key: SchemeKey, mode?: 'single' | 'set'): Scheme {
  const value = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const allowed = new Set<string>(templatesForMode(mode).map((item) => item.key));
  const templates = Array.isArray(value.templates)
    ? value.templates.filter((item): item is TemplateKey => typeof item === 'string' && allowed.has(item))
    : [];
  const uniqueTemplates = [...new Set(templates)].slice(0, templateLimitForMode(mode));
  return {
    key,
    site: value.site === 'MX' ? 'MX' : 'US',
    templates: uniqueTemplates.length ? uniqueTemplates : defaultTemplatesForMode(mode),
    imageTier: value.imageTier === 'standard' ? 'standard' : 'highest',
    styleTemplate:
      typeof value.styleTemplate === 'string' && STYLE_TEMPLATE_KEYS.has(value.styleTemplate)
        ? (value.styleTemplate as StyleTemplate)
        : 'auto',
    keyInfo: typeof value.keyInfo === 'string' ? value.keyInfo.slice(0, 300) : '',
  };
}

function loadSchemes(mode?: 'single' | 'set'): Scheme[] {
  try {
    const text = window.localStorage.getItem(SCHEMES_STORAGE_KEY);
    if (!text) return [defaultScheme('A', mode)];
    const raw: unknown = JSON.parse(text);
    if (!Array.isArray(raw) || !raw.length) return [defaultScheme('A', mode)];
    return raw.slice(0, MAX_SCHEMES).map((item, index) => sanitizeScheme(item, SCHEME_KEYS[index], mode));
  } catch {
    return [defaultScheme('A', mode)];
  }
}

function saveSchemes(schemes: Scheme[]): void {
  try {
    window.localStorage.setItem(SCHEMES_STORAGE_KEY, JSON.stringify(schemes));
  } catch {
    // 隐私模式 / 配额满：记忆失效不影响提交。
  }
}

/** 与 AI 处理草稿池完全同口径：待处理池（排除 已处理/处理中/已删除）。 */
async function fetchDraftPool(ctx: ApiContext, batchId: string): Promise<PoolDraft[]> {
  const batchQuery = batchId === 'all' ? '' : `&selection_run_id=${encodeURIComponent(batchId)}`;
  const drafts: PoolDraft[] = [];
  let offset = 0;
  while (true) {
    const data = await ppRequest<{
      drafts: PoolDraft[];
      pagination?: { has_more?: boolean; returned?: number };
    }>(ctx, `${API_BASE}/drafts?view=summary&limit=500&offset=${offset}${batchQuery}`);
    const pageDrafts = data.drafts || [];
    drafts.push(...pageDrafts);
    if (!data.pagination?.has_more || pageDrafts.length === 0) break;
    offset += data.pagination.returned ?? pageDrafts.length;
  }
  return drafts.filter(
    (draft) => draft.status !== 'deleted' && draft.status !== 'processed' && draft.status !== 'processing',
  );
}

function batchChannelLabel(batch: DraftCollectionBatch): string {
  if (batch.collection_channel === 'shop_collection') return '整店采集';
  if (batch.collection_channel === 'plugin_capture') return '插件采集';
  if (batch.collection_channel === 'daily_selection') return '每日选品';
  if (batch.collection_channel === 'direct_link') return '直链采集';
  // 历史数据没有 collection_channel：按批次 ID 前缀启发式推断。
  if (batch.batch_id.startsWith('shop-')) return '整店采集';
  if (batch.batch_id.length > 20) return '每日选品';
  return '采集批次';
}

function batchLabel(batch: DraftCollectionBatch): string {
  const channel = batchChannelLabel(batch);
  const name = batch.channel_name || batch.batch_id || '采集批次';
  return `${channel} · ${name} · ${batch.count} 条`;
}

const CURRENCY_SYMBOLS: Record<string, string> = {
  CNY: '¥',
  RMB: '¥',
  USD: '$',
  EUR: '€',
  MXN: 'MX$',
  GBP: '£',
};

function formatDraftPrice(draft: PoolDraft): string {
  const currency = String(
    draft.raw_payload?.currency || draft.raw_payload?.price_currency || '',
  ).trim().toUpperCase();
  const rawPrice = String(draft.raw_payload?.price ?? '').trim();
  if (rawPrice) {
    if (!currency) return rawPrice;
    return `${CURRENCY_SYMBOLS[currency] || `${currency} `}${rawPrice}`;
  }
  const cost = draft.cost ?? draft.declared_price;
  return typeof cost === 'number' && Number.isFinite(cost) ? `¥${cost}` : '';
}

/** 排序用数值：优先成本/申报价，其次原币种价格串；取不到返回 NaN（排最后）。 */
function draftPriceValue(draft: PoolDraft): number {
  for (const value of [draft.cost, draft.declared_price]) {
    if (typeof value === 'number' && Number.isFinite(value)) return value;
  }
  const parsed = Number(String(draft.raw_payload?.price ?? '').replace(/[^\d.]/g, ''));
  return Number.isFinite(parsed) ? parsed : Number.NaN;
}

/** 草稿的 SKU 数：0 = 单规格，画卡上不显示 SKU 数。 */
function draftSkuCount(draft: PoolDraft): number {
  const records = draft.raw_payload?.source_variant_records;
  return Array.isArray(records) ? records.length : 0;
}

type SkuClassification = Record<number, 'source' | 'main' | 'auto' | 'ai'>;
type SkuPlan = {
  classification: SkuClassification;
  exclusions: Record<number, string[]>;
};

/**
 * 精选处理：把「SKU 规格图可用性检测结果」换算成提交参数（口径与 AI 处理设置页一致）。
 *
 * - 未检测/全部缺失：统一记 main（直接用生成后的商品主图，规避规格原图中文/非方图被整单拒收）；
 * - clean：逐 SKU 用规格原图（source）；
 * - 检出中文且命中「优化链接 SKU」：剔除含中文的变种，剩余干净 SKU 仍用规格原图（source）；
 * - 等待同步（pending_sync）：显式回落 auto，素材同步后由后端自动补判；
 * - 其余（无规格图 / 规格图过多 / 非方图 / 检测失败）：记 auto —— 导出侧不可用的原图回退主图，
 *   但「AI 重绘」命中这些变种时会覆盖成无文字方图。
 *
 * 注意：网页/插件采集（media_contract_version=1）的商品没有 V2 SKU 媒体绑定，检测会返回
 * missing（media_registry_unavailable），这类链接不落库、永远是 never_judged，auto 策略下
 * 后端重绘不会触发（_sku_redraw_link 返回空）。因此显式记 ai（全部重绘）：有规格原图的变种
 * 按规格原图重绘，缺原图的变种用商品主图重绘兜底，任务完成即预热生成 SKU 规格图。
 */
function buildSkuPlan(
  draftIds: number[],
  results: Record<number, DraftSkuAvailabilityItem>,
  { optimizeSku }: { optimizeSku: boolean },
): SkuPlan {
  const classification: SkuClassification = {};
  const exclusions: Record<number, string[]> = {};
  if (!draftIds.length) return { classification, exclusions };
  const checked = draftIds.some((id) => Boolean(results[id]));
  if (!checked) {
    // 完全没做检测：统一用生成后的主图兜底。
    for (const id of draftIds) classification[id] = 'main';
    return { classification, exclusions };
  }
  for (const id of draftIds) {
    const item = results[id];
    if (!item) {
      // 漏检（极少见）：按 auto 处理，让后端自行兜底。
      classification[id] = 'auto';
      continue;
    }
    if (item.status === 'pending_sync') {
      classification[id] = 'auto';
      continue;
    }
    if (item.status === 'missing') {
      // 采集侧没有 V2 SKU 媒体绑定（media_registry_unavailable）：无法判定原图可用性，
      // 走 ai 全部重绘，缺规格原图的变种用商品主图重绘兜底。
      classification[id] = 'ai';
      continue;
    }
    const chineseKeys = item.chinese_variant_keys || [];
    if (
      optimizeSku
      && item.status === 'unavailable'
      && item.reason === 'chinese_detected'
      && chineseKeys.length > 0
      && !item.all_sku_chinese
    ) {
      exclusions[id] = chineseKeys;
      classification[id] = 'source';
      continue;
    }
    classification[id] = item.status === 'clean'
      ? 'source'
      : item.status === 'skipped' ? 'main' : 'auto';
  }
  return { classification, exclusions };
}

/**
 * 精选处理：本批次 SKU 图 AI 重绘规模（处理前提醒）。
 * 与 AI 处理设置页同一口径：只统计判不通过的变种；无规格图的链接用商品主图重绘算 1 张；
 * 用户选「全用主图」(main) 或等待同步（未定稿）的链接不重绘。每 4 张一组，额外计费 2 积分。
 * ai 模式（media_registry_unavailable 的采集链接）按非剔除变种逐槽位统计，同图只算 1 张，
 * 缺规格原图的变种退到商品主图当参考图。
 */
function estimateSkuRedraw(
  draftIds: number[],
  results: Record<number, DraftSkuAvailabilityItem>,
  classification: SkuClassification,
  exclusions: Record<number, string[]>,
  draftsById: Map<number, PoolDraft>,
): { images: number; groups: number; credits: number } {
  let images = 0;
  for (const id of draftIds) {
    const item = results[id];
    if (!item || item.status === 'pending_sync') continue;
    const mode = classification[id];
    if (!mode || mode === 'main') continue;
    if (mode === 'ai') {
      const draft = draftsById.get(id);
      const records = draft?.raw_payload?.source_variant_records || [];
      const excluded = new Set(exclusions[id] || []);
      const fallback = normalizeCdnImageUrl(draft?.image_url || '');
      const unique = new Set<string>();
      for (const record of records) {
        const key = variantKey(record, variantLabel(record));
        if (!key || excluded.has(key)) continue;
        const image = normalizeCdnImageUrl(record.image_url ?? record.imageUrl ?? '') || fallback;
        if (image) unique.add(image);
      }
      images += unique.size;
      continue;
    }
    if ((item.sku_image_count || 0) <= 0) {
      images += 1; // 无 SKU 图：用商品主图重绘 1 张，整条链接复用
      continue;
    }
    if (item.all_sku_chinese) {
      images += Math.min(4, Math.max(1, item.sku_image_count || 1));
      continue;
    }
    const excluded = new Set(exclusions[id] || []);
    const keys = new Set<string>();
    for (const key of [
      ...(item.chinese_variant_keys || []),
      ...(item.needs_normalize_variant_keys || []),
      ...(item.not_square_variant_keys || []),
    ]) {
      if (!excluded.has(key)) keys.add(key);
    }
    images += Math.min(4, keys.size);
  }
  const groups = Math.ceil(images / REDRAW_GROUP_SIZE);
  return { images, groups, credits: groups * REDRAW_CREDITS_PER_GROUP };
}

/** 原链接：只放行 http(s)，避免 javascript: 等危险地址。 */
function draftSourceUrl(draft: PoolDraft): string {
  const raw = String(draft.raw_payload?.product_link || draft.raw_payload?.source_url || '').trim();
  if (!raw) return '';
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : '';
  } catch {
    return '';
  }
}

function draftTimeValue(draft: PoolDraft): number {
  const parsed = Date.parse(String(draft.created_at || ''));
  return Number.isFinite(parsed) ? parsed : 0;
}

function sortDrafts(drafts: PoolDraft[], sort: SortKey): PoolDraft[] {
  const sorted = [...drafts];
  if (sort === 'latest') return sorted.sort((a, b) => draftTimeValue(b) - draftTimeValue(a) || b.id - a.id);
  if (sort === 'oldest') return sorted.sort((a, b) => draftTimeValue(a) - draftTimeValue(b) || a.id - b.id);
  return sorted.sort((a, b) => {
    const left = draftPriceValue(a);
    const right = draftPriceValue(b);
    const leftOk = Number.isFinite(left);
    const rightOk = Number.isFinite(right);
    if (!leftOk && !rightOk) return b.id - a.id;
    if (!leftOk) return 1;
    if (!rightOk) return -1;
    return sort === 'price_asc' ? left - right : right - left;
  });
}

export function ProductMarketingPage({ onOpenTask, onOpenCollection, isActive = true, mode = 'single' }: Props) {
  const ctx: ApiContext = productProcessingApiContext();
  const [drafts, setDrafts] = useState<PoolDraft[]>([]);
  const [batches, setBatches] = useState<DraftCollectionBatch[]>([]);
  const [schemes, setSchemes] = useState<Scheme[]>(() => loadSchemes(mode));
  const [activeKey, setActiveKey] = useState<SchemeKey>('A');
  // 商品归属的唯一数据源：一个商品只能属于一个方案。
  const [assignments, setAssignments] = useState<Record<number, SchemeKey>>({});
  const [batchId, setBatchId] = useState<string>('all');
  const [sourceType, setSourceType] = useState<SourceFilter>('all');
  const [sort, setSort] = useState<SortKey>('latest');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [listLoading, setListLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [results, setResults] = useState<SubmitResult[]>([]);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  /** 提交前 SKU 规格图可用性检测的状态（对齐 AI 处理设置页）。 */
  const [skuResults, setSkuResults] = useState<Record<number, DraftSkuAvailabilityItem>>({});
  const [skuCheckBusy, setSkuCheckBusy] = useState(false);
  const [skuCheckError, setSkuCheckError] = useState('');
  const [skuCheckProgress, setSkuCheckProgress] = useState({ done: 0, total: 0 });
  /** 当前打开「管理 SKU」抽屉的草稿；null = 关闭。 */
  const [skuDraftId, setSkuDraftId] = useState<number | null>(null);
  // 草稿池请求序号：快速切换批次时只采纳最后一次响应，避免旧响应覆盖新列表。
  const draftsRequestSeqRef = useRef(0);
  const batchIdRef = useRef(batchId);
  batchIdRef.current = batchId;
  // 同一提交内容复用同一个幂等键：超时/响应丢失后重试不会重复建任务、重复冻结积分。
  const submitKeysRef = useRef<Map<string, string>>(new Map());

  useEffect(() => {
    saveSchemes(schemes);
  }, [schemes]);

  useEffect(() => {
    if (!isActive) setSkuDraftId(null);
  }, [isActive]);

  const loadDrafts = async (nextBatchId: string = batchId) => {
    const seq = ++draftsRequestSeqRef.current;
    const requestedBatch = nextBatchId;
    setListLoading(true);
    try {
      const rows = await fetchDraftPool(ctx, requestedBatch);
      if (seq !== draftsRequestSeqRef.current) return;
      setDrafts(rows);
      if (requestedBatch === 'all') {
        // 全部批次视图是完整待处理池：把已被外部删除/处理的草稿从选择中清掉。
        const valid = new Set(rows.map((draft) => draft.id));
        setAssignments((current) => {
          const next: Record<number, SchemeKey> = {};
          let changed = false;
          for (const [id, key] of Object.entries(current)) {
            if (valid.has(Number(id))) next[Number(id)] = key;
            else changed = true;
          }
          return changed ? next : current;
        });
      }
      setError('');
    } catch (cause) {
      if (seq !== draftsRequestSeqRef.current) return;
      setError(cause instanceof Error ? cause.message : '商品加载失败');
    } finally {
      if (seq === draftsRequestSeqRef.current) setListLoading(false);
    }
  };

  const loadBatches = async () => {
    try {
      const data = await ppRequest<{ batches: DraftCollectionBatch[] }>(
        ctx,
        `${API_BASE}/draft-batches?limit=200`,
      );
      // 后端未分组批次返回 batch_id=""，归一成页面哨兵值，避免下拉出现重复空选项。
      setBatches(
        (data.batches || []).map((batch) => ({
          ...batch,
          batch_id: batch.batch_id || '__unassigned__',
        })),
      );
    } catch {
      // 批次只是筛选辅助：拿不到时仍可按全部草稿选品。
      setBatches([]);
    }
  };

  useEffect(() => {
    if (!isActive) return;
    // 首次进入与切回本页签时都刷新草稿池/批次，避免长时间挂着看到旧数据。
    void loadDrafts(batchIdRef.current);
    void loadBatches();
  }, [isActive]);

  const activeScheme = useMemo(
    () => schemes.find((scheme) => scheme.key === activeKey) || schemes[0] || defaultScheme('A', mode),
    [schemes, activeKey],
  );

  const skuDraft = useMemo(
    () => (skuDraftId === null ? null : drafts.find((draft) => draft.id === skuDraftId) || null),
    [drafts, skuDraftId],
  );

  const handleSkuSaved = (updated: MarketingSkuDraft) => {
    const next = updated as PoolDraft;
    setDrafts((current) =>
      current.map((draft) =>
        draft.id === next.id
          ? {
              ...draft,
              ...next,
              // 保留列表摘要里的派生字段（currency/product_link 等），避免价格/链接显示回退。
              raw_payload: { ...(draft.raw_payload || {}), ...(next.raw_payload || {}) },
            }
          : draft,
      ),
    );
    setNotice(`商品 #${next.id} 的 SKU 已更新`);
  };

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    const matched = drafts.filter((draft) => {
      if (sourceType !== 'all') {
        const source = draft.source_type || '';
        if (sourceType === 'other') {
          if (source === 'onebound_api' || source === 'web_manual_capture') return false;
        } else if (source !== sourceType) {
          return false;
        }
      }
      if (!keyword) return true;
      return [draft.title, draft.product_name, draft.raw_payload?.source_title]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(keyword));
    });
    return sortDrafts(matched, sort);
  }, [drafts, sourceType, query, sort]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  // page 可能因为筛选/翻页尺寸变化越界：展示时夹紧，effect 再同步回 state。
  const safePage = Math.min(page, totalPages);
  const pageDrafts = useMemo(
    () => filtered.slice((safePage - 1) * pageSize, safePage * pageSize),
    [filtered, safePage, pageSize],
  );

  useEffect(() => {
    setPage(1);
  }, [batchId, sourceType, sort, query, pageSize]);

  useEffect(() => {
    if (page > totalPages) setPage(totalPages);
  }, [page, totalPages]);

  const counts = useMemo(() => {
    const next: Record<SchemeKey, number> = { A: 0, B: 0, C: 0 };
    for (const key of Object.values(assignments)) next[key] += 1;
    return next;
  }, [assignments]);

  const totalSelected = Object.keys(assignments).length;
  const totalImages = useMemo(
    () => schemes.reduce(
      (sum, scheme) => sum + counts[scheme.key] * (
        scheme.templates.length + (mode === 'single' ? 2 : 1)
      ),
      0,
    ),
    [schemes, counts, mode],
  );

  // 当前方案里已勾选、但被搜索/筛选隐藏的商品数：提交时仍会一起提交，必须显式提示。
  const hiddenSelected = useMemo(() => {
    const visible = new Set(filtered.map((draft) => draft.id));
    let hidden = 0;
    for (const [id, key] of Object.entries(assignments)) {
      if (key === activeKey && !visible.has(Number(id))) hidden += 1;
    }
    return hidden;
  }, [assignments, activeKey, filtered]);

  const updateActiveScheme = (updater: (scheme: Scheme) => Scheme) => {
    setSchemes((current) => current.map((scheme) => (scheme.key === activeKey ? updater(scheme) : scheme)));
  };

  const toggleDraft = (id: number) => {
    if (submitting) return;
    if (!assignments[id] && totalSelected >= MAX_MARKETING_PRODUCTS) {
      setError(`精选处理每次最多 ${MAX_MARKETING_PRODUCTS} 个商品（所有方案合计），请先取消部分选择`);
      return;
    }
    setError('');
    setAssignments((current) => {
      const next = { ...current };
      if (next[id] === activeKey) delete next[id];
      else if (next[id] || Object.keys(next).length < MAX_MARKETING_PRODUCTS) next[id] = activeKey;
      return next;
    });
  };

  const addToActiveScheme = (ids: number[]) => {
    if (submitting) return;
    // 跨方案共用 50 个名额；不把其他方案已选中的商品偷偷搬走。
    const remaining = Math.max(0, MAX_MARKETING_PRODUCTS - totalSelected);
    if (!remaining) {
      setError(`精选处理每次最多 ${MAX_MARKETING_PRODUCTS} 个商品（所有方案合计），请分批处理`);
      return;
    }
    const candidates = [...new Set(ids)].filter((id) => !assignments[id]);
    const addable = candidates.slice(0, remaining);
    if (!addable.length) {
      setNotice(ids.length ? '这些商品都已归属其他方案' : '当前筛选没有可加入的商品');
      setError('');
      return;
    }
    setAssignments((current) => {
      const next = { ...current };
      let slots = Math.max(0, MAX_MARKETING_PRODUCTS - Object.keys(next).length);
      for (const id of addable) {
        if (!next[id] && slots > 0) {
          next[id] = activeKey;
          slots -= 1;
        }
      }
      return next;
    });
    setNotice(`已把 ${addable.length} 个商品加入方案 ${activeKey}${candidates.length > addable.length ? `；每次最多 ${MAX_MARKETING_PRODUCTS} 个，剩余商品请分批处理` : ''}`);
    setError('');
  };

  const clearActiveScheme = () => {
    if (submitting) return;
    setAssignments((current) => {
      const next: Record<number, SchemeKey> = {};
      for (const [id, key] of Object.entries(current)) {
        if (key !== activeKey) next[Number(id)] = key;
      }
      return next;
    });
    setNotice(`已清空方案 ${activeKey} 的选择`);
  };

  const toggleTemplate = (key: TemplateKey) => {
    if (submitting) return;
    // 清掉不属于当前模式的残留版式（热更/切模式后可能悄悄占着名额），
    // 超限时给出提示而不是静默不响应。
    const allowed = new Set<string>(templatesForMode(mode).map((item) => item.key));
    const templates = activeScheme.templates.filter((item) => allowed.has(item));
    const limit = templateLimitForMode(mode);
    if (!templates.includes(key) && templates.length >= limit) {
      setNotice(`最多选 ${limit} 个版式：先取消一个再选`);
      return;
    }
    setNotice('');
    updateActiveScheme((scheme) => {
      const cleaned = scheme.templates.filter((item) => allowed.has(item));
      return cleaned.includes(key)
        ? { ...scheme, templates: cleaned.filter((item) => item !== key) }
        : { ...scheme, templates: [...cleaned, key] };
    });
  };

  const addScheme = () => {
    if (submitting) return;
    if (schemes.length >= MAX_SCHEMES) {
      setNotice(`最多 ${MAX_SCHEMES} 个方案，先删一个再新增`);
      return;
    }
    const key = SCHEME_KEYS[schemes.length];
    setSchemes((current) => [...current, defaultScheme(key, mode)]);
    setActiveKey(key);
  };

  const removeScheme = () => {
    if (submitting) return;
    if (schemes.length <= 1) return;
    if (counts[activeKey] > 0 && !window.confirm(`方案 ${activeKey} 有 ${counts[activeKey]} 个已选商品，删除后选择会一起清除，是否继续？`)) {
      return;
    }
    const remaining = schemes.filter((scheme) => scheme.key !== activeKey);
    // 删除中间方案后，后面的方案顺延字母，归属关系同步映射。
    const mapping = new Map<SchemeKey, SchemeKey>();
    remaining.forEach((scheme, index) => mapping.set(scheme.key, SCHEME_KEYS[index]));
    setAssignments((current) => {
      const next: Record<number, SchemeKey> = {};
      for (const [id, key] of Object.entries(current)) {
        if (key === activeKey) continue;
        const mapped = mapping.get(key);
        if (mapped) next[Number(id)] = mapped;
      }
      return next;
    });
    setSchemes(remaining.map((scheme, index) => ({ ...scheme, key: SCHEME_KEYS[index] })));
    setActiveKey(SCHEME_KEYS[0]);
    setNotice('');
    setError('');
  };

  const changeBatch = (value: string) => {
    setBatchId(value);
    void loadDrafts(value);
  };

  const refresh = () => {
    void loadDrafts();
    void loadBatches();
  };

  /**
   * 提交前对本次所选链接跑「SKU 规格图可用性检测」（对齐 AI 处理设置页）：
   * 分批调用后端并逐批推进进度；返回本次检测到的每个草稿的结论（失败/漏检的不含）。
   * 任一失败抛错，由调用方决定是阻断还是带不检测兜底继续。
   */
  const runSkuAvailabilityCheck = async (draftIds: number[]) => {
    const collected: Record<number, DraftSkuAvailabilityItem> = {};
    if (!draftIds.length) return collected;
    setSkuCheckBusy(true);
    setSkuCheckError('');
    setSkuResults({});
    setSkuCheckProgress({ done: 0, total: draftIds.length });
    try {
      for (let offset = 0; offset < draftIds.length; offset += SKU_CHECK_BATCH_SIZE) {
        const chunk = draftIds.slice(offset, offset + SKU_CHECK_BATCH_SIZE);
        const data = await checkDraftSkuAvailability(ctx, chunk, false, false, false);
        for (const item of data.results) collected[item.draft_id] = item;
        setSkuResults({ ...collected });
        setSkuCheckProgress({
          done: Math.min(offset + SKU_CHECK_BATCH_SIZE, draftIds.length),
          total: draftIds.length,
        });
      }
      return collected;
    } finally {
      setSkuCheckBusy(false);
    }
  };

  const start = async () => {
    if (submitting) return;
    const allowedTemplates = new Set<string>(templatesForMode(mode).map((item) => item.key));
    const templateLimit = templateLimitForMode(mode);
    const entries = schemes
      .map((scheme) => ({
        scheme: {
          ...scheme,
          // 提交前按当前模式/上限再做一次兜底清洗，避免状态残留版式被下发。
          templates: scheme.templates
            .filter((item) => allowedTemplates.has(item))
            .slice(0, templateLimit),
        },
        ids: Object.entries(assignments)
          .filter(([, key]) => key === scheme.key)
          .map(([id]) => Number(id)),
      }))
      .filter((entry) => entry.ids.length > 0);
    if (!entries.length) {
      setError('先在画廊里选择商品');
      return;
    }
    const selectedCount = entries.reduce((sum, entry) => sum + entry.ids.length, 0);
    if (selectedCount > MAX_MARKETING_PRODUCTS) {
      setError(`精选处理每次最多 ${MAX_MARKETING_PRODUCTS} 个商品（所有方案合计），请分批处理`);
      return;
    }
    const missingTemplates = entries.find((entry) => !entry.scheme.templates.length);
    if (missingTemplates) {
      setError(`方案 ${missingTemplates.scheme.key} 至少选 1 个版式`);
      return;
    }
    setSubmitting(true);
    setError('');
    setNotice('');
    setResults([]);
    // 提交前对本次所选链接跑 SKU 规格图可用性检测（与 AI 处理设置页对齐）：
    // 检测结论随提交下发 variant_image_classification / exclusions，任务完成即可按整批
    // 链接规划并预热 SKU 重绘图。检测失败不阻断提交——退回「不检测」口径（全用主图兜底）。
    const allSelectedIds = Array.from(
      new Set(entries.flatMap((entry) => entry.ids)),
    );
    let skuResultsLocal: Record<number, DraftSkuAvailabilityItem> = skuResults;
    try {
      skuResultsLocal = await runSkuAvailabilityCheck(allSelectedIds);
    } catch (cause) {
      skuResultsLocal = {};
      setSkuCheckError(cause instanceof Error ? cause.message : 'SKU 规格图检测失败');
    }
    const skuPlan = buildSkuPlan(allSelectedIds, skuResultsLocal, { optimizeSku: true });
    // 处理前提醒本批次 SKU 图 AI 重绘规模：每 4 张一组，额外计费 2 积分/组。
    const draftsById = new Map(drafts.map((draft) => [draft.id, draft]));
    const redraw = estimateSkuRedraw(
      allSelectedIds,
      skuResultsLocal,
      skuPlan.classification,
      skuPlan.exclusions,
      draftsById,
    );
    if (redraw.images > 0) {
      const confirmed = window.confirm(
        `本批次需重做 ${redraw.images} 张 SKU 图（单张或不足 ${REDRAW_GROUP_SIZE} 张也按 4 宫格出图，空白格自动留白）。\n`
        + `每重做 ${REDRAW_GROUP_SIZE} 张为一组，额外计费 ${REDRAW_CREDITS_PER_GROUP} 积分：共 ${redraw.groups} 组，合计 ${redraw.credits} 积分。\n\n`
        + '确认继续提交精选处理？',
      );
      if (!confirmed) {
        setSubmitting(false);
        setNotice('已暂缓提交：本次 SKU 图 AI 重绘需要确认额外积分后再继续。');
        return;
      }
    }
    const collected: SubmitResult[] = [];
    for (const entry of entries) {
      const body = {
        title: `精选处理任务 · 方案${entry.scheme.key}`,
        draft_ids: entry.ids,
        max_products: 0,
        async_mode: true,
        target_site: entry.scheme.site,
        target_language: entry.scheme.site === 'US' ? 'en' : 'es',
        // 精选处理替代普通四宫格：这里不再请求 four_grid，轮播直接用精选图。
        processing_scope: ['title', 'details', 'product_dimensions', 'marketing_images'],
        marketing_templates: entry.scheme.templates,
        marketing_image_tier: entry.scheme.imageTier,
        marketing_style_template: entry.scheme.styleTemplate,
        marketing_key_info: entry.scheme.keyInfo.trim(),
        marketing_mode: mode,
        image_generation_count: 4,
        max_parallel_drafts: 8,
        // SKU 规格图可用性分流（与 AI 处理设置页完全一致）：
        // classification 决定每个链接用规格原图 / 主图 / 自动；exclusions 剔除含中文变种；
        // strict_sku_source 决定非 1:1 / 偏小规格原图是规范化还是回退主图。
        variant_image_classification: skuPlan.classification,
        variant_image_exclusions: skuPlan.exclusions,
        strict_sku_source: false,
      };
      const signature = JSON.stringify({
        key: entry.scheme.key,
        ids: entry.ids,
        templates: entry.scheme.templates,
        imageTier: entry.scheme.imageTier,
        styleTemplate: entry.scheme.styleTemplate,
        keyInfo: entry.scheme.keyInfo.trim(),
        mode,
        // 检测分流结论也纳入签名：同一批商品重新检测出不同结论时不能复用旧幂等键。
        sku: entry.ids.map((id) => ({ id, m: skuPlan.classification[id], x: skuPlan.exclusions[id] || [] })),
      });
      const idempotencyKey =
        submitKeysRef.current.get(signature)
        || globalThis.crypto?.randomUUID?.()
        || `pm-${entry.scheme.key}-${Date.now()}`;
      submitKeysRef.current.set(signature, idempotencyKey);
      try {
        const data = await ppRequest<SubmitResponse>(ctx, `${API_BASE}/drafts/process`, {
          body,
          headers: {
            'Idempotency-Key': idempotencyKey,
          },
        });
        submitKeysRef.current.delete(signature);
        collected.push({ key: entry.scheme.key, count: entry.ids.length, taskId: data?.task_id });
        // 只清掉提交成功的方案选择；失败方案保留，方便修正后重试。
        setAssignments((current) => {
          const next = { ...current };
          for (const id of entry.ids) if (next[id] === entry.scheme.key) delete next[id];
          return next;
        });
      } catch (cause) {
        collected.push({
          key: entry.scheme.key,
          count: entry.ids.length,
          error: cause instanceof Error ? cause.message : '提交失败',
        });
      }
      setResults([...collected]);
    }
    const succeeded = collected.filter((item) => item.taskId).length;
    if (succeeded === 0) {
      setNotice('');
      setError(collected[0]?.error ? `提交失败：${collected[0].error}` : '提交失败，请稍后重试');
    } else {
      setNotice(`已提交 ${succeeded}/${collected.length} 个方案`);
    }
    setSubmitting(false);
    await loadDrafts(batchIdRef.current);
    void loadBatches();
    const onlyTaskId = collected.length === 1 ? collected[0].taskId : undefined;
    if (succeeded === 1 && onlyTaskId) {
      // 单方案仍保持原来的「提交后直接打开任务详情」。
      onOpenTask?.(onlyTaskId);
    }
  };

  const banner = error || notice;

  return (
    <div className="pm-page">
      <section className="pm-hero">
        <div>
          <p className="pm-eyebrow">PREMIUM LISTING</p>
          <h1>{mode === 'set' ? '套装精选' : '单件精选'}</h1>
          <p className="pm-hero-sub">
            参考原图的版式结构，由 AI 重新拍摄与排版。文案由排版层确定性渲染，
            产品由 AI 照片层保真还原，每个商品按所属方案产出可直接上架的图片。
            {mode === 'set' && '套装模式：自动核对件数，主图由原图抠图合成，保证每一件都在。'}
          </p>
        </div>
        <dl className="pm-hero-stats">
          <div><dt>待精选</dt><dd>{drafts.length}</dd></div>
          <div><dt>已选 / 上限</dt><dd>{totalSelected} / {MAX_MARKETING_PRODUCTS}</dd></div>
        </dl>
      </section>

      {banner && <div className={`pm-banner${error ? ' is-error' : ''}`}>{banner}</div>}

      <ProductDataImportBlock block={BLOCK_COLLECT} title="精品处理素材导入" isActive={isActive} />

      {results.length > 0 && (
        <div className="pm-results">
          {results.map((item) => (
            <div key={item.key} className={`pm-result${item.error ? ' is-error' : ''}`}>
              <span>方案 {item.key} · {item.count} 个商品</span>
              {item.taskId ? (
                <button type="button" onClick={() => onOpenTask?.(item.taskId!)}>
                  打开任务 #{item.taskId}
                </button>
              ) : (
                <em>{item.error || '未创建任务'}</em>
              )}
            </div>
          ))}
        </div>
      )}

      <div className="pm-grid">
        <section className="pm-gallery">
          <header className="pm-gallery-head">
            <div className="pm-gallery-title">
              <h2>商品画廊</h2>
              <p className="pm-gallery-sub">
                当前筛选 {filtered.length} 条 · 方案 {activeKey} 已选 {counts[activeKey]} 个
                {listLoading ? ' · 加载中…' : ''}
              </p>
            </div>
            <div className="pm-gallery-tools">
              <input
                value={query}
                placeholder="搜标题 / 来源标题…"
                aria-label="搜索商品"
                onChange={(event) => setQuery(event.target.value)}
              />
              <button type="button" onClick={refresh}>刷新</button>
            </div>
          </header>

          <div className="pm-filters">
            <select value={batchId} aria-label="按采集批次筛选" onChange={(event) => changeBatch(event.target.value)}>
              <option value="all">全部批次</option>
              <option value="__unassigned__">未分组</option>
              {batches
                .filter((batch) => batch.batch_id !== '__unassigned__')
                .map((batch) => (
                  <option key={batch.batch_id} value={batch.batch_id}>{batchLabel(batch)}</option>
                ))}
            </select>
            <select
              value={sourceType}
              aria-label="按来源筛选"
              onChange={(event) => setSourceType(event.target.value as SourceFilter)}
            >
              <option value="all">全部来源</option>
              <option value="onebound_api">1688 接口</option>
              <option value="web_manual_capture">插件采集</option>
              <option value="other">其他</option>
            </select>
            <select value={sort} aria-label="排序" onChange={(event) => setSort(event.target.value as SortKey)}>
              <option value="latest">最新入池</option>
              <option value="oldest">最早入池</option>
              <option value="price_asc">价格低→高</option>
              <option value="price_desc">价格高→低</option>
            </select>
            <div className="pm-bulk">
              <button type="button" onClick={() => addToActiveScheme(pageDrafts.map((draft) => draft.id))}>
                全选本页
              </button>
              <button type="button" onClick={() => addToActiveScheme(filtered.map((draft) => draft.id))}>
                全选筛选结果
              </button>
              <button type="button" onClick={clearActiveScheme}>清空当前方案</button>
            </div>
          </div>

          {hiddenSelected > 0 && (
            <p className="pm-hidden-note">
              另有 {hiddenSelected} 个已选商品不在当前筛选结果中，提交时仍会一起提交。
            </p>
          )}

          {pageDrafts.length ? (
            <ul className="pm-cards">
              {pageDrafts.map((draft) => {
                const owner = assignments[draft.id];
                const picked = owner === activeKey;
                const price = formatDraftPrice(draft);
                const skuCount = draftSkuCount(draft);
                const sourceUrl = draftSourceUrl(draft);
                return (
                  <li key={draft.id} className="pm-card-wrap">
                    <button
                      type="button"
                      className={`pm-card${picked ? ' is-picked' : ''}${owner && !picked ? ' is-other' : ''}`}
                      aria-pressed={picked}
                      title={owner && !picked ? `点击把商品从方案 ${owner} 移入方案 ${activeKey}` : undefined}
                      onClick={() => toggleDraft(draft.id)}
                    >
                      {/* alicdn 防盗链：带 Referer 直接 403，必须 no-referrer */}
                      <img
                        src={normalizeCdnImageUrl(draft.image_url || '')}
                        alt=""
                        loading="lazy"
                        referrerPolicy="no-referrer"
                      />
                      {owner && (
                        <span className={`pm-card-scheme is-${owner.toLowerCase()}`}>{owner}</span>
                      )}
                      <span className="pm-card-check">{picked ? '✓' : ''}</span>
                      <span className="pm-card-title" title={draft.title}>{draft.title || `商品 #${draft.id}`}</span>
                      <span className="pm-card-batch" title={draft.batch_display_name || '未分组'}>
                        {draft.batch_display_name || '未分组'}
                      </span>
                      <span className="pm-card-meta">
                        #{draft.id}
                        {draft.source_type === 'onebound_api' ? ' · 1688' : draft.source_type === 'web_manual_capture' ? ' · 插件' : ''}
                        {skuCount ? ` · ${skuCount} SKU` : ''}
                        {price ? ` · ${price}` : ''}
                      </span>
                    </button>
                    <div className="pm-card-actions">
                      {sourceUrl && (
                        <a
                          className="pm-card-link"
                          href={sourceUrl}
                          target="_blank"
                          rel="noreferrer noopener"
                          title="打开原链接"
                        >
                          原链接
                        </a>
                      )}
                      <button
                        type="button"
                        className="pm-card-sku"
                        onClick={() => setSkuDraftId(draft.id)}
                        title={skuCount ? `管理 SKU（${skuCount} 个，可改名或删除）` : '单规格商品，无需管理 SKU'}
                      >
                        管理 SKU{skuCount ? ` · ${skuCount}` : ''}
                      </button>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <div className="pm-empty">
              {drafts.length ? (
                <>
                  <p>当前筛选没有可精选的商品。</p>
                  <button
                    type="button"
                    onClick={() => {
                      setQuery('');
                      setSourceType('all');
                      if (batchId !== 'all') changeBatch('all');
                    }}
                  >
                    清除筛选
                  </button>
                </>
              ) : (
                <>
                  <p>还没有可精选的商品。</p>
                  <button type="button" onClick={() => onOpenCollection?.()}>去采集商品</button>
                </>
              )}
            </div>
          )}

          <div className="pm-pager">
            <span>共 {filtered.length} 条 · 第 {safePage}/{totalPages} 页</span>
            <div>
              <select
                value={pageSize}
                aria-label="每页数量"
                onChange={(event) => setPageSize(Number(event.target.value))}
              >
                {PAGE_SIZES.map((size) => (
                  <option key={size} value={size}>每页 {size}</option>
                ))}
              </select>
              <button type="button" disabled={safePage <= 1} onClick={() => setPage(safePage - 1)}>
                上一页
              </button>
              <button type="button" disabled={safePage >= totalPages} onClick={() => setPage(safePage + 1)}>
                下一页
              </button>
            </div>
          </div>
        </section>

        <aside className="pm-panel">
          <div className="pm-panel-head">
            <h2>出图配置</h2>
            {mode === 'single' && (
              <span className="pm-processing-notice">（当前版本处理时长较长，请少量处理）</span>
            )}
            {schemes.length > 1 && (
              <button type="button" className="pm-scheme-remove" onClick={removeScheme}>
                删除当前方案
              </button>
            )}
          </div>

          <button
            type="button"
            className="pm-start"
            disabled={!totalSelected || totalSelected > MAX_MARKETING_PRODUCTS || submitting}
            onClick={() => void start()}
          >
            {submitting
              ? (skuCheckBusy && skuCheckProgress.total > 0
                ? `检测 SKU 规格图 ${skuCheckProgress.done}/${skuCheckProgress.total}…`
                : '提交中…')
              : `开始精选（共 ${totalSelected} 个商品 / ${totalImages} 张图）`}
          </button>
          {skuCheckError && (
            <p className="pm-processing-notice is-error">SKU 规格图检测失败（已跳过，本次按主图兜底）：{skuCheckError}</p>
          )}

          <div className="pm-schemes" role="tablist" aria-label="配置方案">
            {schemes.map((scheme) => (
              <button
                key={scheme.key}
                type="button"
                role="tab"
                aria-selected={scheme.key === activeKey}
                className={`pm-scheme-tab${scheme.key === activeKey ? ' is-active' : ''}`}
                onClick={() => setActiveKey(scheme.key)}
              >
                方案 {scheme.key}
                <em>{counts[scheme.key]}</em>
              </button>
            ))}
            {schemes.length < MAX_SCHEMES && (
              <button type="button" className="pm-scheme-add" onClick={addScheme}>+ 新增方案</button>
            )}
          </div>

          <div className="pm-field-row">
            <label className="pm-field">
              目标市场
              <select
                value={activeScheme.site}
                onChange={(event) =>
                  updateActiveScheme((scheme) => ({ ...scheme, site: event.target.value as SiteCode }))
                }
              >
                <option value="US">美国 · English</option>
                <option value="MX">墨西哥 · Español</option>
              </select>
            </label>

            <div className="pm-field">
              <span>画质档位</span>
              <div className="pm-templates">
                <button
                  type="button"
                  className={`pm-template${activeScheme.imageTier === 'standard' ? ' is-picked' : ''}`}
                  aria-pressed={activeScheme.imageTier === 'standard'}
                  onClick={() => updateActiveScheme((scheme) => ({ ...scheme, imageTier: 'standard' }))}
                >
                  <strong>快速</strong>
                  <em>更快</em>
                </button>
                <button
                  type="button"
                  className={`pm-template${activeScheme.imageTier === 'highest' ? ' is-picked' : ''}`}
                  aria-pressed={activeScheme.imageTier === 'highest'}
                  onClick={() => updateActiveScheme((scheme) => ({ ...scheme, imageTier: 'highest' }))}
                >
                  <strong>稳定</strong>
                  <em>出图更保真、质感更好</em>
                </button>
              </div>
            </div>
          </div>

          <div className="pm-field">
            <span>
              {mode === 'set'
                ? '精选版式（选 1–6 个，套装会额外产出 1 张纯白底主图）'
                : '精选版式（选 1–4 个，另自动产出纯白底主图；主图含多件时逐件各一张）'}
            </span>
            <div className="pm-templates">
              {templatesForMode(mode).map((item) => {
                const picked = activeScheme.templates.includes(item.key);
                return (
                  <button
                    key={item.key}
                    type="button"
                    className={`pm-template${picked ? ' is-picked' : ''}`}
                    aria-pressed={picked}
                    title={item.hint}
                    onClick={() => toggleTemplate(item.key)}
                  >
                    <strong>{item.label}</strong>
                    <em>{item.hint}</em>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="pm-field">
            <span>共通模板（不按品类写死，工具也能用亮色）</span>
            <div className="pm-templates">
              {STYLE_TEMPLATES.map((item) => {
                const picked = activeScheme.styleTemplate === item.key;
                return (
                  <button
                    key={item.key}
                    type="button"
                    className={`pm-template${picked ? ' is-picked' : ''}`}
                    aria-pressed={picked}
                    title={item.hint}
                    onClick={() =>
                      updateActiveScheme((scheme) => ({ ...scheme, styleTemplate: item.key }))
                    }
                  >
                    <strong>{item.label}</strong>
                    <em>{item.hint}</em>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="pm-field">
            <span>重要信息（选填）</span>
            <textarea
              className="pm-keyinfo"
              rows={4}
              maxLength={300}
              value={activeScheme.keyInfo}
              placeholder="写必须体现的信息：材质 / 尺寸 / 使用场景 / 卖点；只写商品真实具备的，留空交给 AI。"
              onChange={(event) =>
                updateActiveScheme((scheme) => ({ ...scheme, keyInfo: event.target.value }))
              }
            />
            <em>卖点写进英文文案，场景/氛围影响画面；文字不会画进图里。</em>
          </div>
        </aside>
      </div>

      {skuDraft && (
        <MarketingSkuDrawer
          draft={skuDraft}
          onClose={() => setSkuDraftId(null)}
          onSaved={handleSkuSaved}
        />
      )}
    </div>
  );
}
