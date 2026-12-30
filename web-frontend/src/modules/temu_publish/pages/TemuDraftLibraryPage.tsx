import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { httpBlob } from "../../../transport/http/client";
import { temuPublishApi } from "../api/temuPublishApi";
import { TemuDraftBulkBar, type BulkField } from "../components/TemuDraftBulkBar";
import { BackupDialog } from "../components/BackupDialog";
import { localStore, parsePublishError } from "../data/localStore";
import type { DraftCategoryMemo, ProductTemplate, VariantTemplate } from "../data/localStore";
import { BatchManualConfig } from "../components/BatchManualConfig";
import { TemuBatchEditPage, type BatchEditField } from "../components/TemuBatchEditPage";
import { TemuBatchImagePage } from "../components/TemuBatchImagePage";
import { DEFAULT_SHIPMENT_DAYS } from "../components/ShipmentDaysPicker";
import {
  categoryQueryPlan,
  decideCategoryPath,
  type CategoryQueryResult,
} from "../utils/categoryMatch";
import { categoryPathFromDto, categoryName } from "../utils/categoryPath";
import { buildDraftForPublish, isTransientPublishError } from "../data/batchPublish";
import { DRAFT_IMAGES_KEY, resolveEntryImages } from "../data/draftImages";
import { DRAFT_SKU_FIELDS_KEY, type SkuFieldStore } from "../data/skuPricing";
import { precheckBatchItem, precheckFixTarget } from "../data/batchPrecheck";
import { autoFillSourceTexts } from "../data/attrAutofill";
import { estimateAttributePicks } from "../data/attrEstimate";
import {
  badAttrValuePredicate,
  deleteDraftAttrPrefill,
  readAttrPicksHistory,
  readAttrPicksHistoryAt,
  readAttrPicksHistoryLatest,
  readDraftAttrPrefills,
  saveDraftAttrPrefills,
  storageScope,
  type DraftAttrPrefill,
} from "../data/attrPicksStore";
import { missingRequiredNames, visibleProperties } from "../data/attributeModel";
import type { AttrPickMap } from "../data/attributeModel";
import type {
  TemuAttributes,
  TemuCategory,
  TemuDraftEdit,
  TemuDraftEntry,
  TemuDraftLibrary,
  TemuPublishPrefill,
  TemuWarehouseGroup,
} from "../types";
import { TEMU_LIBRARY_FOCUS_KEY, TEMU_LIBRARY_RETRY_EVENT, TEMU_LIBRARY_RETRY_KEY } from "../types";
import "../styles/temuPublish.css";

type Filter = "all" | "ai" | "pod" | "direct";

/** 美国站（批量发布只发这一个站，运费模板/仓库都要按它查） */
const SITE_ID = 100;

/** 「编辑」「分类」「备注」「隐藏」都只改本机：写 localStorage，刷新后仍生效，但不回写产品处理。 */
const DRAFT_EDITS_KEY = "temu_draft_edits_v1";
const DRAFT_CATS_KEY = "temu_draft_categories_v1";
const DRAFT_HIDDEN_KEY = "temu_draft_hidden_v1";
const DRAFT_REMARKS_KEY = "temu_draft_remarks_v1";

/**
 * 每页条数：30。
 *
 * 之前一次拉 80 条、前端切 50/页 —— 首屏要同时下载 50 张缩略图（每张都走鉴权 blob），
 * 滚动和翻页都在等图。改成服务端分页 30/页：只拉当前页、只解码当前页的图。
 */
const PAGE_SIZE = 30;
/**
 * 入成品库时自动按标题匹配 Temu 类目：一次最多补这么多条、并发这么多路。
 * 限流是为了别在打开页面时同时打几十个 category.match（网关有每分钟限流）。
 */
const AUTO_LIMIT = 24;
/**
 * 入成品库时就给每条成品把产品属性估一遍。
 *
 * 一次最多处理这么多条：同一类目只打一次 attrs（后端还有 1 小时缓存），
 * 限流只是防止一次开页面把网关打满；剩下的下次进页面继续。
 */
const ATTR_ESTIMATE_LIMIT = 60;
const AUTO_CONCURRENCY = 3;
/** 搜索输入的防抖：边打边发请求会打断列表 */
const SEARCH_DEBOUNCE_MS = 300;

/** 本机存储按登录账号分 key：换账号不能看到上一个人的编辑/备注/隐藏/分类。 */
/** 批量剩余时间预估：按已完成条目的平均耗时估算（完成后才显示） */
function batchEtaText(state: { done?: number; total?: number; startedAt?: number }): string {
  const { done = 0, total = 0, startedAt = 0 } = state;
  if (!done || !total || !startedAt) return "";
  const elapsedSeconds = (Date.now() - startedAt) / 1000;
  const remainSeconds = Math.round((elapsedSeconds / done) * (total - done));
  if (remainSeconds < 30) return "，预计剩余不足 1 分钟";
  if (remainSeconds < 3600) return `，预计剩余约 ${Math.max(1, Math.round(remainSeconds / 60))} 分钟`;
  return `，预计剩余约 ${Math.floor(remainSeconds / 3600)} 小时 ${Math.round((remainSeconds % 3600) / 60)} 分钟`;
}

function scoped(key: string): string {
  return `${key}:${localStore.storageScope()}`;
}

function loadMap<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as T) : fallback;
  } catch {
    return fallback;
  }
}

function saveMap(key: string, value: unknown) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // 本机存储不可用时不阻塞操作
  }
}

function loadDraftEdits(): Record<string, TemuDraftEdit> {
  try {
    const raw = window.localStorage.getItem(scoped(DRAFT_EDITS_KEY));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? (parsed as Record<string, TemuDraftEdit>) : {};
  } catch {
    return {};
  }
}

/** 「按变种改」的结果：成品 id → 变种 key → 改过的字段（只存改过的） */
function loadDraftSkuFields(): SkuFieldStore {
  try {
    const raw = window.localStorage.getItem(scoped(DRAFT_SKU_FIELDS_KEY));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? (parsed as SkuFieldStore) : {};
  } catch {
    return {};
  }
}

/** 「批量编辑产品图片」的结果：entry.id → 轮播图列表（只存改过的行） */
function loadDraftImages(): Record<string, string[]> {
  try {
    const raw = window.localStorage.getItem(scoped(DRAFT_IMAGES_KEY));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? (parsed as Record<string, string[]>) : {};
  } catch {
    return {};
  }
}

const EDIT_FIELDS: Array<{ key: keyof TemuDraftEdit; label: string; placeholder?: string }> = [
  { key: "title", label: "产品标题" },
  { key: "sku", label: "SKU 货号" },
  { key: "declared_price", label: "申报价格" },
  { key: "suggested_price", label: "建议售价" },
  { key: "stock", label: "库存" },
  { key: "length_cm", label: "长 (cm)" },
  { key: "width_cm", label: "宽 (cm)" },
  { key: "height_cm", label: "高 (cm)" },
  { key: "weight_g", label: "重量 (g)" },
];

/**
 * 这条成品还缺什么才能直接发（提交内容里缺失会被平台驳回的字段）。
 *
 * 依据 docs/temu-goods-add-成功样例.json 的必填结构 + 实测清单：
 * 类目 / 申报价 / 货号 / 重量 / 三边尺寸 是硬性前置，库存 0 允许（商品建出来是不可售）。
 */
function draftMissingFields(
  entry: TemuDraftEntry,
  categoryMemo: Record<string, DraftCategoryMemo>,
): string[] {
  const missing: string[] = [];
  // 只认「发布页真选过」的 Temu 类目：成品自带的 category_name 是自由文本，
  // 不是类目 id，发布时照样得选，所以不能算齐
  if (!categoryMemo[entry.id]?.label) missing.push("类目");
  const price = Number(entry.declared_price);
  if (!Number.isFinite(price) || price <= 0) missing.push("申报价");
  if (!entry.sku) missing.push("货号");
  const weight = Number(entry.weight_g);
  if (!Number.isFinite(weight) || weight <= 0) missing.push("重量");
  const dims = [entry.length_cm, entry.width_cm, entry.height_cm].map(Number);
  if (dims.some((value) => !Number.isFinite(value) || value <= 0)) missing.push("尺寸");
  return missing;
}

/** 尺寸/重量摘要：30×22×4 cm · 350 g，缺的用 — 占位 */
function specSummary(entry: TemuDraftEntry): string {
  const dim = [entry.length_cm, entry.width_cm, entry.height_cm]
    .map((value) => {
      const number = Number(value);
      return Number.isFinite(number) && number > 0 ? String(number) : "—";
    })
    .join("×");
  const weight = Number(entry.weight_g);
  const weightText = Number.isFinite(weight) && weight > 0 ? `${weight} g` : "— g";
  return `${dim} cm · ${weightText}`;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function isPublicHttp(path: string): boolean {
  if (!/^https?:\/\//i.test(path)) return false;
  return !/^https?:\/\/(127\.0\.0\.1|localhost)(:|\/|$)/i.test(path);
}

/** 本地媒体走带鉴权的 httpBlob，公网图片直接给 <img>。 */
/** 元素接近视口才返回 true：缩略图懒加载用，避免一屏几十张同时打鉴权请求。 */
function useNearViewport(margin = "300px"): [(node: Element | null) => void, boolean] {
  const [visible, setVisible] = useState(false);
  const observerRef = useRef<IntersectionObserver | null>(null);
  const ref = useCallback(
    (node: Element | null) => {
      observerRef.current?.disconnect();
      observerRef.current = null;
      if (!node) return;
      if (typeof IntersectionObserver === "undefined") {
        setVisible(true);
        return;
      }
      observerRef.current = new IntersectionObserver(
        (entries) => {
          if (entries.some((entry) => entry.isIntersecting)) {
            setVisible(true);
            observerRef.current?.disconnect();
            observerRef.current = null;
          }
        },
        { rootMargin: margin },
      );
      observerRef.current.observe(node);
    },
    [margin],
  );
  return [ref, visible];
}

function useDraftImage(path?: string): string {
  const [src, setSrc] = useState("");
  useEffect(() => {
    let alive = true;
    let objectUrl = "";
    setSrc("");
    if (!path) return;
    if (isPublicHttp(path)) {
      setSrc(path);
      return;
    }
    void httpBlob(path)
      .then((blob) => {
        if (!alive) return;
        objectUrl = URL.createObjectURL(blob);
        setSrc(objectUrl);
      })
      .catch(() => {
        if (alive) setSrc("");
      });
    return () => {
      alive = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path]);
  return src;
}

function DraftThumb({
  path,
  alt,
  onPreview,
}: {
  path: string;
  alt: string;
  onPreview?: (src: string, alt: string) => void;
}) {
  // 滚到附近才去取图；没有 path 直接占位
  const [thumbRef, inView] = useNearViewport();
  const src = useDraftImage(inView || !path ? path : "");
  // 图裂了（图床封禁/地址失效）不能让 alt 长标题撑爆缩略图列：换占位文案
  const [broken, setBroken] = useState(false);
  useEffect(() => setBroken(false), [src]);
  // 还没滚到 / 还没取回图：占位框；真没有图才显示「无预览」
  if (!src)
    return path ? (
      <div className="temu-draft-thumb" ref={thumbRef} aria-busy="true" />
    ) : (
      <div className="temu-draft-thumb is-empty" ref={thumbRef}>
        无预览
      </div>
    );
  if (broken)
    return (
      <div className="temu-draft-thumb is-empty" ref={thumbRef} title="图片加载失败">
        图不可用
      </div>
    );
  if (!onPreview)
    // alicdn 图床校验 Referer：带上本机地址会 403，缩略图整个空白
    return (
      <img
        className="temu-draft-thumb"
        src={src}
        alt={alt}
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setBroken(true)}
        ref={thumbRef}
      />
    );
  return (
    <button
      type="button"
      className="temu-draft-thumb-button"
      onClick={() => onPreview(src, alt)}
      title="点击放大预览"
      ref={thumbRef}
    >
      <img
        className="temu-draft-thumb"
        src={src}
        alt={alt}
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setBroken(true)}
      />
    </button>
  );
}

/**
 * 成品里的金额都是「元」（POD 导出表、AI 结果口径一致），发布页用「分」。
 * 带入时统一 ×100，避免把 ¥150 当成 1.5 元发出去。
 */
/**
 * 价格文本：四舍五入到「分」（两位小数）后去掉多余的零。
 *
 * 成品里的价可能带多位小数（导出表按成本算出来的），直接带进发布页会在提交时
 * 被「最多两位小数」拦下；这里先规整到分，用户看到的数和最终提交的一分不差。
 */
function moneyText(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "";
  const amount = Number(value);
  if (!Number.isFinite(amount) || amount <= 0) return "";
  return String(Math.round(amount * 100) / 100);
}

function numericText(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "";
  const number = Number(value);
  return Number.isFinite(number) ? String(number) : "";
}

/** 金额（元）展示；空值显示破折号。 */
function yuanText(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const amount = Number(value);
  return Number.isFinite(amount) ? `¥${amount.toFixed(2)}` : "—";
}

/** 长×宽×高（cm），缺任一项就按已知的显示。 */
function dimensionText(entry: TemuDraftEntry): string {
  const parts = [entry.length_cm, entry.width_cm, entry.height_cm].map((item) => numericText(item) || "-");
  return parts.every((item) => item === "-") ? "—" : `${parts.join(" × ")} cm`;
}

/** 变种规格：颜色 / 尺码（名称取成品里的变种属性名）。 */
function specText(entry: TemuDraftEntry): string {
  const pairs = [
    entry.spec_name_1 && entry.spec_value_1 ? `${entry.spec_name_1}：${entry.spec_value_1}` : "",
    entry.spec_name_2 && entry.spec_value_2 ? `${entry.spec_name_2}：${entry.spec_value_2}` : "",
  ].filter(Boolean);
  return pairs.length ? pairs.join(" · ") : "—";
}

/** 站点下面的第二行：优先显示上次选过的 Temu 类目，其次成品自带类目，都没有才提示去发布页选。 */
function siteCategoryLabel(
  entry: TemuDraftEntry,
  memo: Record<string, DraftCategoryMemo>,
): string {
  const hit = memo[entry.id];
  if (hit?.label) return hit.auto ? `自动 · ${hit.label}` : hit.label;
  return entry.category_name || "发布页选类目";
}

/**
 * 类目这一格的三态：
 * - picked：发布页真选过 Temu 叶子类目，能直接发
 * - draft：只有成品自带的分类（POD 模板里手填的文字、AI 采集的路径），
 *   它**不是** Temu 类目 ID，发布前还得去发布页选一次
 * - none：两样都没有，必须选
 */
/** 类目路径里的叶子 catId；还没选到叶子就返回 0。 */
function leafCatIdOf(path?: TemuCategory[]): number {
  const leaf = path?.[path.length - 1];
  return leaf?.isLeaf ? Number(leaf.catId) || 0 : 0;
}

/**
 * 从 goods.add 的返回里挑商品 id。
 *
 * 不同网关字段名不一样（goodsId / goods_id / productId / gid / id），还有把结果
 * 再包一层（result / data）的。后台 submissions.goods_id_from_result 是同一套
 * 顺序，这里只用于「批量完成」那行提示，取不到就不显示，别影响发布结果。
 */
/**
 * 批次运行标记（localStorage + 心跳）。
 *
 * 为什么不用组件 state：跑批途中切到别的模块，本页会被卸载（WorkspaceShell 是条件渲染），
 * 而旧批次还在后台一条条提交。切回来 state 归零 → 用户以为没在跑 → 再开一批 →
 * 同一批成品被提交两次（接口非幂等，店铺里就多出重复商品）。
 * 存 localStorage 连刷新都能识别；2 分钟没心跳视为已死（刷新会真的杀掉 JS 循环）。
 */
const BATCH_RUN_KEY = "temu_publish_batch_running_at";
const BATCH_STOP_KEY = "temu_publish_batch_stop";
const BATCH_HEARTBEAT_TIMEOUT = 120_000;

/**
 * 一批活：同一个产品模板（= 同一个 Temu 末级类目）下的若干条成品。
 *
 * 为什么必须分组：勾选的一批成品经常横跨好几个类目（一个店铺一天几十款，
 * 托特包/化妆包/桌布混在一起勾）。拿第一条标题匹配出来的类目套给整批，
 * 属性对不上的会失败，属性对得上的就被**发成错类目**——后者比失败更难收拾。
 */
type BatchGroup = {
  /**
   * 这个类目的产品模板。`null` = 还没存过，等「按成品自动拼一份」（见 buildAutoTemplate）。
   * 自动拼也拼不出（必填属性估不全）才整组跳过。
   */
  template: ProductTemplate | null;
  /** 这一组的 Temu 类目路径（自动拼模板要用它拉属性表） */
  categoryPath: TemuCategory[];
  /** 这类成品的 Temu 类目路径文案（末级类目一致才在一组） */
  categoryName: string;
  entries: TemuDraftEntry[];
};

/** 一次发布的活儿：条目 + 它该用的模板（取自所属分组） */
type BatchTask = {
  entry: TemuDraftEntry;
  template: ProductTemplate;
  categoryLabel: string;
  /** 第几批（0 基），多批时进度文案要显示 */
  groupIndex: number;
};

function readBatchStore(key: string): string {
  try {
    return window.localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}

function writeBatchStore(key: string, value: string) {
  try {
    if (value) window.localStorage.setItem(key, value);
    else window.localStorage.removeItem(key);
  } catch {
    // 配额满 / 隐私模式不该让发布流程崩掉：标记失效最坏只是少一层并发保护
  }
}

/** 是否有别的批次还在提交（含切页 / 刷新前发起的那一批）。 */
function batchRunningElsewhere(): boolean {
  const at = Number(readBatchStore(BATCH_RUN_KEY) || 0);
  return at > 0 && Date.now() - at < BATCH_HEARTBEAT_TIMEOUT;
}

/** 用户点了「停止」：写标记，跑批的循环每轮读一次（跨实例也停得掉）。 */
function batchStopRequested(): boolean {
  return readBatchStore(BATCH_STOP_KEY) === "1";
}

function pickGoodsId(result: unknown): string {
  if (!result || typeof result !== "object") return "";
  const record = result as Record<string, unknown>;
  for (const key of ["goodsId", "goods_id", "productId", "product_id", "gid", "id"]) {
    const value = record[key];
    if (value !== undefined && value !== null && String(value).trim() !== "") return String(value);
  }
  for (const key of ["result", "data"]) {
    const nested = pickGoodsId(record[key]);
    if (nested) return nested;
  }
  return "";
}

/**
 * 属性预填里「填了几个」：估出来的 picks 里真正有值的项数。
 * 只用于界面显示，不参与任何判定。
 */
function estimatedPickCount(prefill?: DraftAttrPrefill, leafCatId?: number): number {
  if (!prefill) return 0;
  // 类目换过了但还没重估：旧数字属于另一个类目，不能拿来显示
  if (leafCatId && Number(prefill.catId) !== Number(leafCatId)) return 0;
  return Object.values(prefill.picks ?? {}).filter(
    (pick) => Number(pick?.vid ?? 0) > 0 || String(pick?.text ?? "").trim(),
  ).length;
}

function categoryState(
  entry: TemuDraftEntry,
  memo: Record<string, DraftCategoryMemo>,
): "picked" | "auto" | "draft" | "none" {
  const hit = memo[entry.id];
  if (hit?.label) return hit.auto ? "auto" : "picked";
  if (entry.category_name) return "draft";
  return "none";
}

/** 成品来源标签：AI 处理 / POD / 直链采集 */
function sourceLabelOf(source: TemuDraftEntry["source"]): string {
  if (source === "direct") return "直链采集";
  return source === "ai" ? "AI 处理" : "POD";
}

/** POD 导出里申报价 / 重量 / 尺寸是模板占位值，界面上要提醒人工核对。 */
function buildNeedsReview(entry: TemuDraftEntry): string[] | undefined {
  return entry.source === "pod" ? ["申报价", "重量", "长宽高"] : undefined;
}

function entryPrefill(
  entry: TemuDraftEntry,
  memo?: Record<string, DraftCategoryMemo>,
  attrPrefills?: Record<string, DraftAttrPrefill>,
  /** 「批量编辑产品图片」改过的图；不传就用成品自带的轮播图 */
  imageOverrides?: Record<string, string[]>,
  /** 「按变种改」的覆盖：成品 id → 变种 key → 改过的字段 */
  skuPriceOverrides?: SkuFieldStore,
): TemuPublishPrefill {
  const weightG = numericText(entry.weight_g);
  const length = numericText(entry.length_cm);
  const width = numericText(entry.width_cm);
  const height = numericText(entry.height_cm);
  return {
    title: entry.title || entry.subtitle,
    images: resolveEntryImages(entry, imageOverrides),
    detailImages: entry.detail_images ?? [],
    sku: entry.sku || "",
    weightKg: weightG ? (Number(weightG) / 1000).toFixed(3) : "",
    lengthCm: length,
    widthCm: width,
    heightCm: height,
    sourceLabel: sourceLabelOf(entry.source),
    sourceKind: entry.source,
    // 成品和发布页现在都用「元」，原样带过去；换算成「分」是提交前的事
    supplierPrice: moneyText(entry.declared_price),
    // 变种覆盖：只带这条成品自己的；取值统一走 resolveSkuField
    skuFields: skuPriceOverrides?.[entry.id],
    suggestedPrice: moneyText(entry.suggested_price),
    // 库存原样带入（0 也是有效值：先建品后补库存）；只有真的没值才留空
    stock: numericText(entry.stock),
    specName1: entry.spec_name_1 || "",
    specValue1: entry.spec_value_1 || "",
    specName2: entry.spec_name_2 || "",
    specValue2: entry.spec_value_2 || "",
    // 全部规格值 + 每个 SKU 一行：发布页据此一次铺满变种表，
    // 不用用户再手填「颜色」和「尺码」，也不用再点一次生成
    specValues1: entry.spec_values_1 ?? [],
    specValues2: entry.spec_values_2 ?? [],
    variants: entry.variants ?? [],
    description: entry.description || "",
    sourceUrl: entry.source_url || "",
    // 带上 id 和上次选过的类目：发布页选完会回写，下次带入直接选中
    draftId: entry.id,
    categoryPath: memo?.[entry.id]?.path,
    // 入成品库时按类目估好的属性：带进去直接铺上，发布页只补剩下没估到的
    attrPicks: attrPrefills?.[entry.id]?.picks,
    attrPicksCatId: attrPrefills?.[entry.id]?.catId,
    attrGuessedPids: attrPrefills?.[entry.id]?.guessedPids,
    // 进发布页要人工核对的字段：POD 导出里是模板占位值，参考价则是「算出来的」不是填的，
    // 产品属性则是按类目「估」的（第一个可用选项），更要人看
    needsReview: [...(buildNeedsReview(entry) ?? []), ...(attrPrefills?.[entry.id] ? ["产品属性（自动估）"] : [])],
  };
}

/**
 * 端到端自动分类：查询计划（属性锚定词优先）→ 逐个打 category.match → 多查询互验裁决。
 *
 * 单个查询失败不影响其它查询（网关抖动常见）；裁决没有结论（多个标题查询冲突且
 * 没有锚定）就返回 null —— 宁缺勿错，绝不拿猜的类目硬发。
 */
async function matchEntryCategoryPath(entry: {
  title?: string;
  subtitle?: string;
  source_attributes?: Array<{ name: string; value: string }>;
}): Promise<TemuCategory[] | null> {
  const plan = categoryQueryPlan({
    title: entry.title || entry.subtitle || "",
    sourceAttributes: entry.source_attributes,
  });
  const results: CategoryQueryResult[] = [];
  for (const { text, kind } of plan) {
    try {
      const response = await temuPublishApi.matchCategory(text, 100);
      const paths = (response?.categoryPathDTOS ?? [])
        .map((dto) => categoryPathFromDto(dto))
        .filter((path) => path.length > 0);
      results.push({ kind, paths });
    } catch {
      // 单个查询失败不影响其它查询
    }
  }
  return decideCategoryPath(results);
}

export function TemuDraftLibraryPage({
  onUseDraft,
  onCreateProduct,
  onOpenHistory,
  isActive = true,
}: {
  onUseDraft: (prefill: TemuPublishPrefill) => void;
  onCreateProduct?: () => void;
  /** 跳「发布历史」：发过的商品在成品库里已经看不到了，得有个地方能回看 */
  onOpenHistory?: () => void;
  /** 页签是否激活：keep-alive 下切走后不重复拉失败台账。 */
  isActive?: boolean;
}) {
  const [data, setData] = useState<TemuDraftLibrary | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  /** 只看「发布失败过」的成品（按本机失败台账的标题匹配） */
  const [onlyFailed, setOnlyFailed] = useState(false);
  /**
   * 失败台账（后端 temu_publish_submissions）：以它为准 —— 本机清缓存/换机器都还在。
   * 本机台账（localStore.failures）只兜底老记录。切回页面时刷新。
   */
  const [failedLedger, setFailedLedger] = useState<{ ids: string[]; titles: string[] }>({
    ids: [],
    titles: [],
  });
  /** 只看「待人工」的成品：类目没配上、或必填属性估不出来的 */
  const [onlyManual, setOnlyManual] = useState(false);
  /**
   * 待人工向导：把「待人工 N」从筛选变成逐条补完的流。
   * ids 在开始时冻结（补的过程中列表会变），补好一条（不再待人工）自动跳下一条。
   */
  const [wizard, setWizard] = useState<{ ids: string[]; index: number } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<{ src: string; alt: string } | null>(null);
  const [edits, setEdits] = useState<Record<string, TemuDraftEdit>>(loadDraftEdits);
  /**
   * 「批量编辑产品图片」改过的图（entry.id → 轮播图列表）。
   *
   * 单独一份存储而不是塞进 TemuDraftEdit：那边的字段全是字符串，
   * save 时统一 String()，数组进去会被拍成 "[object Object]"。
   */
  const [imageEdits, setImageEdits] = useState<Record<string, string[]>>(loadDraftImages);
  /** 变种级 SKU 覆盖：成品 id → 变种 key → 改过的字段（价/库存/尺寸/重量/货号） */
  const [skuFields, setSkuFields] = useState<SkuFieldStore>(loadDraftSkuFields);
  const [categories, setCategories] = useState<string[]>(() =>
    loadMap<string[]>(scoped(DRAFT_CATS_KEY), []),
  );
  const [catOf, setCatOf] = useState<Record<string, string>>(() =>
    loadMap<Record<string, string>>(scoped(DRAFT_CATS_KEY) + ":map", {}),
  );
  const [remarks, setRemarks] = useState<Record<string, string>>(() =>
    loadMap<Record<string, string>>(scoped(DRAFT_REMARKS_KEY), {}),
  );
  const [hidden, setHidden] = useState<string[]>(() => loadMap<string[]>(scoped(DRAFT_HIDDEN_KEY), []));
  /** 批量备注 / 批量删除的弹窗：选中哪些条、输入了什么 */
  const [remarkTargets, setRemarkTargets] = useState<string[]>([]);
  const [remarkText, setRemarkText] = useState("");
  const [deleteTargets, setDeleteTargets] = useState<string[]>([]);
  const [page, setPage] = useState(1);
  /**
   * 每个批次的起始偏移：后端每次只取每批的一页（20 个），
   * 点「加载更多」把它推进 20 —— 一个批次里放 500 个商品也能一个个翻出来，
   * 而每次请求的成本恒定（不会因为 500 而变慢）。
   */
  const [itemOffset, setItemOffset] = useState(0);
  /** 后续页追加进来的条目（第一页仍在 data.entries 里，避免重复拉） */
  const [deepEntries, setDeepEntries] = useState<TemuDraftEntry[]>([]);
  /** 输入框里的即时值；防抖 300ms 后才写进 query 触发请求 */
  const [queryInput, setQueryInput] = useState("");
  const [query, setQuery] = useState("");
/** 数据备份弹窗（导出 / 导入） */
  const [backupOpen, setBackupOpen] = useState(false);
  const [productTemplates, setProductTemplates] = useState<ProductTemplate[]>(() =>
    localStore.productTemplates(),
  );
  const [variantTemplates, setVariantTemplates] = useState<VariantTemplate[]>(() =>
    localStore.variantTemplates(),
  );
  const [picker, setPicker] = useState<"product" | "variant" | null>(null);
  // 点「用于发布」先弹基础信息确认，确认后才带进发布页
  const [confirmEntry, setConfirmEntry] = useState<TemuDraftEntry | null>(null);
  // 成品 → 上次在发布页选过的 Temu 类目：进页面/切回来都重读，刚选完的能立刻显示
  const [categoryMemo, setCategoryMemo] = useState<Record<string, DraftCategoryMemo>>(() =>
    localStore.draftCategories(),
  );
  /** 成品 → 入成品库时按叶子类目估出来的产品属性（点「用于发布」直接带进发布页） */
  const [attrPrefills, setAttrPrefills] = useState<Record<string, DraftAttrPrefill>>(() =>
    readDraftAttrPrefills(storageScope()),
  );
  const [productTpl, setProductTpl] = useState("");
  const [variantTpl, setVariantTpl] = useState("");
  const [batchState, setBatchState] = useState<{
    running: boolean;
    text: string;
    /** 进度可视化：已完成数/总数/开始时间（用于百分比与剩余时间） */
    done?: number;
    total?: number;
    startedAt?: number;
  }>({
    running: false,
    text: "",
  });
  // 批量发布弹窗：勾完直接发，模板在弹窗里选（不再要求先去菜单里「引用产品模板」）
  const [batchOpen, setBatchOpen] = useState(false);
  /** 整页批量编辑（勾选 → 独立页面逐行改，和 Temu 后台同一套交互） */
  const [batchEditOpen, setBatchEditOpen] = useState(false);
  /** 整页批量编辑产品图片（对齐店小秘：选类型/方式 → 执行 → 更新） */
  const [batchImageOpen, setBatchImageOpen] = useState(false);
  /**
   * 「去补」目标：预检/确认单上被拦的条目带着原因跳过来，
   * 批量编辑只列这些行、高亮缺的列（不然几十条里找那几条又是满表扫）。
   */
  const [batchFix, setBatchFix] = useState<{
    ids: string[];
    fields: BatchEditField[];
    page: "edit" | "image";
  } | null>(null);

  /**
   * 「去补」：把被拦条目的原因翻译成「去哪个页面改哪个字段」，只列这些行。
   * 字段问题 → 批量编辑（高亮缺的列）；只有图片问题 → 批量图片编辑；
   * 原因全是模板/配置（没类目没仓库）→ 没得补，不给按钮。
   */
  const openFix = (items: { id: string; blocked: string[] }[]) => {
    const fields = new Set<BatchEditField>();
    let wantsImage = false;
    let hasField = false;
    for (const item of items) {
      for (const reason of item.blocked) {
        const fix = precheckFixTarget(reason);
        if (!fix) continue;
        if (fix.page === "image") wantsImage = true;
        else {
          fields.add(fix.field);
          hasField = true;
        }
      }
    }
    const ids = items.map((item) => item.id);
    if (hasField) {
      setBatchFix({ ids, fields: Array.from(fields), page: "edit" });
      setBatchEditOpen(true);
    } else if (wantsImage) {
      setBatchFix({ ids, fields: [], page: "image" });
      setBatchImageOpen(true);
    }
  };
  // 批量发布「现场配置」出来的临时产品模板（不落盘）：没选产品模板时用它
  const [manualTemplate, setManualTemplate] = useState<ProductTemplate | null>(null);
  // 批量发布里被「24 小时内重复提交」挡下的条目：不算失败，单独列出来
  const [batchSkipped, setBatchSkipped] = useState<string[]>([]);
  /**
   * 中止标志：批量发布是逐条提交（接口非幂等），发到一半发现模板/类目选错时
   * 必须能停 —— 否则 30 条错货全发出去，得去 Temu 后台一条条删。
   * 用 ref 而不是 state：循环里要读到最新值，state 会是闭包里的旧快照。
   */
  const batchAbortRef = useRef(false);
  /** 预检里有问题的条目：默认跳过（发出去也是白跑一趟），用户可改成照发 */
  const [skipBroken, setSkipBroken] = useState(true);
  /**
   * 发布确认单。
   *
   * 用户没手选模板时：按每条成品自己的类目分组 → 每组配一个模板 → 弹这张单子，
   * **必须手点「确认发布」才真的提交**。以前是 3 秒倒计时自动开跑，
   * 手一抖点错就真上架了（接口非幂等，发出去收不回来），所以改成显式确认。
   */
  const [publishConfirm, setPublishConfirm] = useState<
    null | {
      groups: BatchGroup[];
      /** 按各组模板预检后能发的总条数（确认单上要显示真实数字） */
      runnable: number;
      /** 各组里预检能发的条数（和 groups 顺序对齐；组行要显示「可发 N」） */
      runnableCounts: number[];
      /** 被预检拦下的条目明细（确认单上「去补」要拿它跳到批量编辑对应列） */
      blockedItems: { id: string; title: string; blocked: string[] }[];
      /** 这批勾选进来的总条数（含预检不过的；确认单数字要和实际提交对得上） */
      total: number;
      /** 开确认单时「跳过发不出去的」开关状态——决定实际会提交几条 */
      skipBroken: boolean;
      /** 被排除的条目说明（没模板 / 没类目），没有就空串 */
      note: string;
      /** 用了「按成品临时拼的模板」时的说明（属性是估的，要让人知道） */
      autoNote: string;
      /** 纯猜属性明细（发布前透明化）：只含有猜值的条目 */
      guessedAttrs: {
        id: string;
        title: string;
        items: Array<{ name: string; value: string }>;
      }[];
      /** 必填但估不出来的属性名（发之前必须人工补） */
      manualAttrNames: string[];
      /** 会发到哪家店：认错店是这行最贵的错误，必须写在确认单上 */
      shopName: string;
    }
  >(null);
  /** 当前店铺名（确认单上要显示；只取一次，切店铺由 settings 那边负责刷新） */
  const shopNameRef = useRef("");
  /** 正在按标题匹配类目（按钮要显示「匹配中…」并防重复点） */
  const [autoMatching, setAutoMatching] = useState(false);

  const [editing, setEditing] = useState<TemuDraftEntry | null>(null);
  const [editForm, setEditForm] = useState<TemuDraftEdit>({});

  /**
   * 请求序号：搜索是边打边发的，两个请求可能乱序回来。
   * 只有「最后一次」的结果才允许写进状态，否则用户会看到上一秒那个关键字的列表
   * （或者刚清空的搜索又被旧结果填回来）。
   */
  const loadSeqRef = useRef(0);

  const load = async (
    refresh = false,
    override?: { page?: number; filter?: Filter; query?: string },
  ) => {
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setError("");
    try {
      const nextFilter = override?.filter ?? filter;
      const result = await temuPublishApi.draftLibrary({
        page: override?.page ?? page,
        pageSize: PAGE_SIZE,
        source: nextFilter === "all" ? "" : nextFilter,
        q: override?.query ?? query,
        itemOffset,
        refresh,
      });
      if (seq !== loadSeqRef.current) return; // 已经有更新的请求了，丢掉这份结果
      setData(result);
      if (itemOffset > 0) {
        // 「加载更多」拿到的是每批的下一段，和第一页不重叠 → 追加而不是替换
        setDeepEntries((prev) => {
          const merged = new Map(prev.map((entry) => [entry.id, entry]));
          for (const entry of result.entries) merged.set(entry.id, entry);
          return [...merged.values()];
        });
      } else {
        setDeepEntries([]);
      }
      // 后端会把越界页码夹回最后一页，以前端返回值为准
      setPage(result.page);
    } catch (cause) {
      if (seq !== loadSeqRef.current) return;
      setError(errorMessage(cause));
    } finally {
      // 旧请求收尾时不能把 loading 关掉：新请求还在飞
      if (seq === loadSeqRef.current) setLoading(false);
    }
  };

  /**
   * 切页 / 换筛选 / 改关键字：把「加载更多」的进度一起归零。
   * 不归零的话，上一屏追加进来的条目会跟新结果混在一起（数量对不上、还删不掉）。
   */
  const goPage = (next: number) => {
    setItemOffset(0);
    setDeepEntries([]);
    setPage(next);
  };

  // 页码 / 页签 / 关键字任一变化都走一次请求：翻页只拉这一页，不再一次拉 80 条
  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, filter, query, itemOffset]);

  // 翻页、换页签、改关键字都清空勾选：批量操作必须只作用于「你现在看得见的这些」，
  // 否则跨页残留的勾选会让人以为在发 30 条、实际发了 60 条。
  useEffect(() => {
    setSelected(new Set());
  }, [page, filter, query]);

  // 搜索防抖：停止输入 300ms 后才发请求
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = queryInput.trim();
      if (next !== query) {
        setQuery(next);
        goPage(1);
      }
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [queryInput, query]);

  /** 拉后端失败台账（每页 200，最多 5 页 = 1000 条失败，远超实际）；失败就靠本机兜底。 */
  const syncFailedLedger = async () => {
    try {
      const ids = new Set<string>();
      const titles = new Set<string>();
      for (let page = 1; page <= 5; page += 1) {
        const data = await temuPublishApi.publishHistory({ status: "failed", page, pageSize: 200 });
        const rows = Array.isArray(data?.items) ? data.items : [];
        for (const row of rows) {
          if (row.draft_id) ids.add(row.draft_id);
          if (row.title?.trim()) titles.add(row.title.trim());
        }
        if (rows.length < 200) break;
      }
      setFailedLedger({ ids: [...ids], titles: [...titles] });
    } catch {
      // 后端不可用：本机台账兜底照常
    }
  };

  useEffect(() => {
    if (!isActive) return;
    const sync = () => {
      setCategoryMemo(localStore.draftCategories());
      // 估填/必填项也要跟着刷：发布页补完属性切回来，「待人工」计数和向导要立刻反映
      setAttrPrefills(readDraftAttrPrefills(storageScope()));
      void syncFailedLedger();
    };
    setTimeout(sync, 0);
    window.addEventListener("focus", sync);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.removeEventListener("focus", sync);
      document.removeEventListener("visibilitychange", sync);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isActive]);

  // 本页数据：来源筛选与分页都已在后端完成，这里只合并「本机编辑」并剔除本机隐藏
  const entries = useMemo(
    () => [...(data?.entries ?? []), ...deepEntries]
      .filter((entry) => !hidden.includes(entry.id))
      .map((entry) => (edits[entry.id] ? { ...entry, ...edits[entry.id] } : entry)),
    [data, deepEntries, edits, hidden],
  );

  /**
   * 发布失败过的成品：后端台账为准（换机器都还在），本机台账兜底老记录。
   * id + 标题双匹配：老失败记录没 draft_id 就按标题对。
   *
   * 发成功的成品会自动移出成品库，所以这里没有「已发布」筛选的意义；
   * 反过来「失败过」是真实存在的状态 —— 这类成品要么改完重发、要么删掉，
   * 不该和人堆在一起靠翻找。
   */
  const failedIdSet = new Set(failedLedger.ids);
  const failedTitleSet = new Set([
    ...failedLedger.titles,
    ...localStore.failures().map((item) => item.draftTitle.trim()).filter(Boolean),
  ]);
  const isFailedEntry = (entry: TemuDraftEntry) =>
    failedIdSet.has(entry.id) || failedTitleSet.has((entry.title || "").trim());
  const failedCount = entries.filter((entry) => isFailedEntry(entry)).length;
  /**
   * 「待人工」清单：类目没配上的（自动匹配也没结论）或必填属性估不出来的
   * （估填只能标 manual，填不了）。这两类发之前必须人动手，集中亮出来。
   */
  const manualIds = new Set<string>();
  for (const entry of entries) {
    const hasCategory = Boolean(categoryMemo[entry.id]?.path?.length);
    const manualNames = attrPrefills[entry.id]?.manualNames ?? [];
    if (!hasCategory || manualNames.length) manualIds.add(entry.id);
  }
  const visibleEntries = entries.filter((entry) => {
    if (onlyFailed && !isFailedEntry(entry)) return false;
    if (onlyManual && !manualIds.has(entry.id)) return false;
    return true;
  });

  /** 排序：默认（后端顺序，最新在前）/ 标题 / 更新时间。只排本页已加载的条目 */
  const [sortKey, setSortKey] = useState<"default" | "title" | "updated">("default");
  const sortedEntries = useMemo(() => {
    if (sortKey === "default") return visibleEntries;
    const copy = [...visibleEntries];
    if (sortKey === "title") {
      copy.sort((a, b) => (a.title || "").localeCompare(b.title || "", "zh"));
    } else {
      copy.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
    }
    return copy;
  }, [visibleEntries, sortKey]);

  /** 向导前进（到队尾就收工） */
  const advanceWizard = () =>
    setWizard((current) => {
      if (!current) return null;
      const next = current.index + 1;
      return next < current.ids.length ? { ...current, index: next } : null;
    });

  // 当前这条补好了（不再待人工）→ 自动跳下一条：补完属性切回库页，进度自己往前走
  useEffect(() => {
    if (!wizard) return;
    const currentId = wizard.ids[wizard.index];
    if (currentId && !manualIds.has(currentId)) advanceWizard();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wizard, manualIds]);

  /**
   * 发布历史点「去修这条」过来：找到那条成品自动打开（=整表预填进发布页）。
   * 只尝试一次：条目可能不在当前页，找不到就清标记，避免以后每次进库都触发。
   */
  const focusHandledRef = useRef(false);
  useEffect(() => {
    if (focusHandledRef.current || !entries.length) return;
    let focusId = "";
    try {
      focusId = window.sessionStorage.getItem(TEMU_LIBRARY_FOCUS_KEY) || "";
    } catch {
      focusId = "";
    }
    if (!focusId) return;
    focusHandledRef.current = true;
    try {
      window.sessionStorage.removeItem(TEMU_LIBRARY_FOCUS_KEY);
    } catch {
      // 清不掉也无所谓：标记只消费一次
    }
    // reselect: 前缀 = 发布历史「重选属性」：旧模板估的属性只会害人，先清掉再打开
    const reselect = focusId.startsWith("reselect:");
    const wanted = reselect ? focusId.slice("reselect:".length) : focusId;
    // 没有来源成品 id 的老失败记录按标题找（失败台账记的就是标题）
    const target = wanted.startsWith("title:")
      ? entries.find(
          (entry) => (entry.title || "").trim() === wanted.slice("title:".length).trim(),
        )
      : entries.find((entry) => entry.id === wanted);
    if (!target) return;
    const attrMap = reselect
      ? Object.fromEntries(Object.entries(attrPrefills).filter(([id]) => id !== target.id))
      : attrPrefills;
    if (reselect) {
      deleteDraftAttrPrefill(storageScope(), target.id);
      setAttrPrefills(attrMap);
    }
    onUseDraft(entryPrefill(target, categoryMemo, attrMap, imageEdits, skuFields));
  }, [entries, categoryMemo, attrPrefills, onUseDraft]);

  /**
   * 发布历史「批量重试」带过来的清单：清旧估填 + 自动勾选，用户直接点「批量发布」。
   *
   * 为什么要清估填：失败大头是「类目属性模板变了」，旧估填按旧模板给的值留着
   * 只会再败一遍 —— 清掉后估填 effect 会按新模板重估（同「重选属性」的语义）。
   * 按 id 匹配，老记录没有 draft_id 就按标题对。只消费一次。
   */
  const retryHandledRef = useRef(false);
  /** 库页签已挂载时 entries 不变、effect 不重跑：事件通道叫醒它（同预填的双通道） */
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    const wake = () => setRetryTick((value) => value + 1);
    window.addEventListener(TEMU_LIBRARY_RETRY_EVENT, wake);
    return () => window.removeEventListener(TEMU_LIBRARY_RETRY_EVENT, wake);
  }, []);
  useEffect(() => {
    if (retryHandledRef.current || !entries.length) return;
    let raw = "";
    try {
      raw = window.sessionStorage.getItem(TEMU_LIBRARY_RETRY_KEY) || "";
    } catch {
      raw = "";
    }
    if (!raw) return;
    retryHandledRef.current = true;
    try {
      window.sessionStorage.removeItem(TEMU_LIBRARY_RETRY_KEY);
    } catch {
      // 清不掉也无所谓：标记只消费一次
    }
    let ids: string[] = [];
    let titles: string[] = [];
    try {
      const parsed = JSON.parse(raw) as { ids?: string[]; titles?: string[] };
      ids = Array.isArray(parsed.ids) ? parsed.ids : [];
      titles = Array.isArray(parsed.titles) ? parsed.titles : [];
    } catch {
      return;
    }
    const titleSet = new Set(titles.map((title) => title.trim()));
    const matches = (entry: TemuDraftEntry) =>
      ids.includes(entry.id) || titleSet.has((entry.title || "").trim());
    const found = new Map<string, TemuDraftEntry>();
    for (const entry of entries) {
      if (matches(entry)) found.set(entry.id, entry);
    }
    const scope = storageScope();
    const finalize = () => {
      const targets = [...found.values()];
      if (!targets.length) return;
      // 清旧估填：存档和内存都清，估填 effect 才会按新模板重估
      for (const target of targets) deleteDraftAttrPrefill(scope, target.id);
      setAttrPrefills((current) => {
        const next = { ...current };
        for (const target of targets) delete next[target.id];
        return next;
      });
      // 目标不一定在当前页（库按时间倒序分页）：把不在的并进可见列表，
      // 否则勾选会静默落空。翻页时 deepEntries 会照常清掉，不影响既有语义。
      setDeepEntries((prev) => {
        const visibleIds = new Set((data?.entries ?? []).map((entry) => entry.id));
        const merged = new Map(prev.map((entry) => [entry.id, entry]));
        for (const target of targets) {
          if (!visibleIds.has(target.id)) merged.set(target.id, target);
        }
        return [...merged.values()];
      });
      setSelected(new Set(targets.map((target) => target.id)));
    };
    // 当前页没找齐就逐页扫（标题/老 id 的目标常不在第一页）
    const seenTitles = new Set([...found.values()].map((entry) => (entry.title || "").trim()));
    const missing =
      ids.some((id) => !found.has(id)) || [...titleSet].some((title) => !seenTitles.has(title));
    if (!missing) {
      finalize();
      return;
    }
    void (async () => {
      // ① 先扫普通聚合页（便宜）：能覆盖在聚合口径内的目标
      for (let next = 1; next <= 10; next += 1) {
        let result: Awaited<ReturnType<typeof temuPublishApi.draftLibrary>>;
        try {
          result = await temuPublishApi.draftLibrary({
            page: next,
            pageSize: 100,
            source: "",
            q: "",
            itemOffset: 0,
          });
        } catch {
          break;
        }
        for (const entry of result.entries ?? []) {
          if (matches(entry)) found.set(entry.id, entry);
        }
        if (next >= (result.pages ?? 1)) break;
      }
      // ② 普通聚合每任务只出前 20 条，配额外的目标要走搜索（q 会把任务项扫全）
      for (const title of titleSet) {
        if ([...found.values()].some((entry) => (entry.title || "").trim() === title)) continue;
        try {
          const result = await temuPublishApi.draftLibrary({
            page: 1,
            pageSize: 20,
            source: "",
            q: title.slice(0, 60),
            itemOffset: 0,
          });
          for (const entry of result.entries ?? []) {
            if (matches(entry)) found.set(entry.id, entry);
          }
        } catch {
          // 单条搜不到不影响其它
        }
      }
      finalize();
    })();
  }, [entries, retryTick]);
  /**
   * 入成品库时**按标题自动分好 Temu 类目**，省掉「先选一次类目」这一步。
   *
   * 只处理「还没有类目记忆」的成品，一次最多 AUTO_LIMIT 条、并发 3：
   * - 结果写成 memo 但带 `auto: true`，UI 上标「自动」，人工选过的不会被覆盖
   * - 匹配失败/没有叶子路径就跳过，下次进页面再试（不记空值，否则永远不重试）
   * - 只是为了少点一次，**不代替确认**：类目错了发出去要下架重发，界面必须看得出来
   */
  const autoCategorizingRef = useRef(false);
  useEffect(() => {
    if (autoCategorizingRef.current || !entries.length) return;
    const pending = entries
      .filter((entry) => !categoryMemo[entry.id]?.label)
      .filter((entry) => (entry.title || entry.subtitle || "").trim().length >= 8)
      .slice(0, AUTO_LIMIT);
    if (!pending.length) return;
    autoCategorizingRef.current = true;
    let alive = true;
    void (async () => {
      const queue = [...pending];
      const worker = async () => {
        for (;;) {
          const entry = queue.shift();
          if (!entry || !alive) return;
          try {
            // 属性锚定词优先 + 多查询互验 + 只收可见叶子（categoryMatch.matchEntryCategoryPath）
            const leafPath = await matchEntryCategoryPath(entry);
            if (!leafPath) continue;
            localStore.rememberDraftCategory(entry.id, leafPath, { auto: true });
            if (alive) setCategoryMemo(localStore.draftCategories());
          } catch {
            // 单条匹配失败不影响其它成品；下次进页面会再试
          }
        }
      };
      await Promise.all(Array.from({ length: AUTO_CONCURRENCY }, () => worker()));
    })().finally(() => {
      if (alive) autoCategorizingRef.current = false;
    });
    return () => {
      alive = false;
      autoCategorizingRef.current = false;
    };
    // categoryMemo 故意不进依赖：写入后会触发自己，加进去会无限循环
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entries]);

  /**
   * 入成品库时把产品属性**估一遍**，点「用于发布」就不用再手点 8 个下拉。
   *
   * 估的口径见 `data/attrEstimate.ts`：同类目上次填的 > 标题点名 > 第一个可用选项。
   * 猜出来的值都会标 `guessed`，发布页会提示「按类目估的，请核对」。
   *
   * 限流：attrs 按 catId 缓存在内存里（同类目 N 条成品只打一次网关），
   * 一次最多 ATTR_ESTIMATE_LIMIT 条，剩下的下次进页面继续。
   */
  const attrEstimateCacheRef = useRef(new Map<number, TemuAttributes>());
  /** 本次会话里拉失败的类目：不再重试（否则「一直失败 + 一直重跑」会把网关打爆） */
  const attrEstimateFailedRef = useRef(new Set<number>());
  const attrEstimatingRef = useRef(false);
  /**
   * 跑完一轮后自增，触发下一轮。
   *
   * 必须有这一下：自动分类是异步分批补类目的，估填启动时 memo 里可能只有一部分；
   * 若那一轮还在跑，新的 memo 进来会被 `attrEstimatingRef` 挡掉，之后再也没有
   * 触发点 —— 剩下的成品就永远估不上。
   */
  const [estimateTick, setEstimateTick] = useState(0);
  useEffect(() => {
    if (attrEstimatingRef.current || !entries.length) return;
    const scope = storageScope();
    const pending = entries
      .map((entry) => ({ entry, leaf: leafCatIdOf(categoryMemo[entry.id]?.path) }))
      .filter(({ entry, leaf }) => {
        // 没有叶子类目就没法知道有哪些属性 —— 等自动分类把类目补上再估
        if (!leaf) return false;
        // 这个类目刚拉失败过：本次会话不再试，别把网关打爆
        if (attrEstimateFailedRef.current.has(leaf)) return false;
        const saved = attrPrefills[entry.id];
        if (!saved || Number(saved.catId) !== leaf) return true;
        // 同类目历史变新了（用户在发布页把属性改对了）→ 重估，
        // 否则其他成品还留着上一次猜出来的值，用户会以为「改一次都跟着变」
        return Number(saved.historyAt ?? 0) !== readAttrPicksHistoryAt(scope, leaf);
      })
      .slice(0, ATTR_ESTIMATE_LIMIT);
    if (!pending.length) return;

    attrEstimatingRef.current = true;
    let alive = true;
    void (async () => {
      const next: Record<string, DraftAttrPrefill> = {};
      for (const { entry, leaf } of pending) {
        if (!alive) break;
        let attrs = attrEstimateCacheRef.current.get(leaf);
        if (!attrs) {
          try {
            attrs = await temuPublishApi.attributes(leaf);
            attrEstimateCacheRef.current.set(leaf, attrs);
          } catch {
            // 拉不到就不写结果（写了空值等于「这条永远不再试」），
            // 但本次会话先别重复打网关
            attrEstimateFailedRef.current.add(leaf);
            continue;
          }
        }
        try {
          const result = estimateAttributePicks({
            attributes: attrs,
            texts: autoFillSourceTexts({
              // subtitle 是任务名（"AI 视频"这类），不是商品描述，不进匹配文本
              title: entry.title || entry.subtitle,
              description: entry.description,
              categoryNames: [entry.category_name ?? ""],
            }),
            history: readAttrPicksHistory(scope, leaf),
            // 换类目遇到同一个属性（品牌/材质），上次怎么填的照样是证据
            historyByPid: readAttrPicksHistoryLatest(scope),
            // 采集属性（材质=PU…）+ 变种规格值：真实事实，比标题字符串硬得多
            sourceAttrs: entry.source_attributes ?? [],
            specTexts: [
              ...(entry.spec_values_1 ?? []),
              ...(entry.spec_values_2 ?? []),
              ...(entry.variants ?? []).flatMap((variant) => [
                variant.color ?? "",
                variant.size ?? "",
              ]),
            ],
            // 失败教训：被 Temu 拒过的 (属性, 值) 不再给
            badValue: badAttrValuePredicate(scope),
          });
          const guessedItems = result.items
            .filter((item) => item.source === "guess" || item.source === "number-guess")
            .map((item) => ({ name: item.name, value: item.value }));
          next[entry.id] = {
            catId: leaf,
            picks: result.picks,
            at: Date.now(),
            guessed: result.guessed,
            guessedPids: result.items
              .filter((item) => item.source === "guess" || item.source === "number-guess")
              .map((item) => item.pid),
            // 发布前透明化：猜了什么名字什么值，确认单里亮出来
            guessedItems,
            // 必填但估不出来：进「待人工」清单
            manualNames: result.manual,
            // 记下这次用的是哪一版历史：历史变新了就说明该重估
            historyAt: readAttrPicksHistoryAt(scope, leaf),
          };
        } catch {
          // 单条估挂不能让整批停：这条下次进页面再试。
          // 也不能往外抛 —— 抛了会让 finally 的 tick 再跑一轮，异常再抛 → 死循环。
        }
      }
      if (alive && Object.keys(next).length) {
        saveDraftAttrPrefills(scope, next);
        setAttrPrefills((current) => ({ ...current, ...next }));
      }
    })().finally(() => {
      if (!alive) return;
      attrEstimatingRef.current = false;
      // 再跑一轮：这期间可能又有成品被自动分类补上了类目。
      // 没有 pending 时下一轮会直接 return，不会自激。
      setEstimateTick((value) => value + 1);
    });
    return () => {
      alive = false;
      attrEstimatingRef.current = false;
    };
    // attrPrefills 故意不进依赖：写入后会触发自己，加进去会无限循环
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entries, categoryMemo, estimateTick]);

  const totalCount = data?.total ?? 0;
  const totalPages = Math.max(1, data?.pages ?? 1);
  const currentPage = Math.min(page, totalPages);

  useEffect(() => {
    if (!preview && !confirmEntry) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (preview) setPreview(null);
      if (confirmEntry) setConfirmEntry(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [preview, confirmEntry, batchOpen]);

  /**
   * 勾选的成品如果都被匹配到同一个叶子类目，现场配置就直接预填它：
   * 用户只需填属性 + 选运费仓库，不用再搜一次类目。
   */
  const batchCommonCategory = useMemo(() => {
    const ids = Array.from(selected);
    if (!ids.length) return [];
    const paths = ids.map((id) => categoryMemo[id]?.path);
    // 必须每一条都匹配到了类目：只要有一条没有，整批套同一个类目就会把那条塞错类目
    if (paths.some((path) => !path?.length)) return [];
    const leafId = paths[0]?.[paths[0].length - 1]?.catId;
    if (!leafId) return [];
    const same = paths.every((path) => path?.[path.length - 1]?.catId === leafId);
    const first = paths[0];
    return same && first ? first : [];
  }, [selected, categoryMemo]);

  /**
   * 勾了多条却没法整批共用一套类目/属性时，得说清原因 ——
   * 否则用户只看到「类目是空的」，以为功能坏了，然后整批套错类目。
   */
  const batchCategoryConflict = useMemo(() => {
    // 勾 1 条也一样要说：没类目时批量发照样发不出去，别只对多选提示
    if (!selected.size || batchCommonCategory.length) return "";
    const missing = Array.from(selected).filter((id) => !categoryMemo[id]?.path?.length).length;
    if (missing) {
      return `有 ${missing} 条还没匹配到 Temu 类目，整批没法共用一套属性：先单独「用于发布」把它们选好类目，或分批发。`;
    }
    return "所选成品不属于同一叶子类目（属性按类目定义，不同类目不可共用）：关闭弹窗直接点「批量发布」将按类目自动分批执行；如需手动配置，请在下方选择类目并整批应用。";
  }, [selected, categoryMemo, batchCommonCategory]);

  /**
   * 整批同一个叶子类目时，用第一条成品估好的属性当批量配置的初值。
   * 类目不一致就不传：不同类目的 pid 完全不同，混着填只会塞错值。
   */
  const batchCommonPicks = useMemo(() => {
    if (!batchCommonCategory.length) return undefined;
    const leaf = batchCommonCategory[batchCommonCategory.length - 1]?.catId;
    const first = Array.from(selected)
      .map((id) => attrPrefills[id])
      .find((item) => item && Number(item.catId) === Number(leaf));
    return first?.picks;
  }, [batchCommonCategory, selected, attrPrefills]);

  const selectedIds = () => Array.from(selected);

  /** 「用于发布」二次确认：确认后才把这条成品带进发布页。 */
  const confirmUseDraft = () => {
    if (!confirmEntry) return;
    onUseDraft(entryPrefill(confirmEntry, categoryMemo, attrPrefills, imageEdits, skuFields));
    setConfirmEntry(null);
  };

  /** 勾选的成品（批量发布/批量编辑都按这个口径，和表格里看到的行一致）。 */
  const batchTargets = useMemo(
    () => entries.filter((entry) => selected.has(entry.id)),
    [entries, selected],
  );

  /**
   * 切页 / 刷新前发起的那一批可能还在后台跑（本页组件被卸载过，state 已归零）。
   * 挂载时认领一下：把进度条和「停止」放回来；心跳停了就放开状态并刷新列表。
   */
  useEffect(() => {
    if (!batchRunningElsewhere()) return;
    setBatchState({ running: true, text: "另一处发起的批量发布还在提交…" });
    const timer = window.setInterval(() => {
      if (batchRunningElsewhere()) return;
      window.clearInterval(timer);
      setBatchState({
        running: false,
        text: "上一次批量发布已结束（在其它页签或切换页面前完成）",
      });
      void load();
    }, 2000);
    return () => window.clearInterval(timer);
    // 只在挂载时认领一次：本实例自己的进度由 runBatchPublish 维护
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * 发布前预检：把「这条注定发不出去」的原因先算出来，别等一条条跑完才失败。
   * 纯本地计算（不传图、不打网关），所以可以跟着模板切换实时刷新。
   */
  const batchPrecheck = useMemo(() => {
    const template = productTemplates.find((item) => item.name === productTpl) ?? manualTemplate;
    const variant = variantTemplates.find((item) => item.name === variantTpl) ?? null;
    if (!template) {
      return batchTargets.map((entry) => ({
        id: entry.id,
        title: entry.title || entry.sku || "（无标题）",
        blocked: ["还没选产品模板（或在下面现场配置完）"],
        warnings: [] as string[],
      }));
    }
    return batchTargets.map((entry) => {
      const precheck = precheckBatchItem(entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields), template, variant);
      return {
        id: entry.id,
        title: entry.title || entry.sku || "（无标题）",
        blocked: precheck.blocked,
        warnings: precheck.warnings,
      };
    });
  }, [
    batchTargets,
    productTemplates,
    productTpl,
    manualTemplate,
    variantTemplates,
    variantTpl,
    categoryMemo,
    attrPrefills,
    // 图片批量编辑 / 变种覆盖也影响预检（轮播图不足、变种字段坏值）——
    // 漏了就会「保存完预检还是旧结果」
    imageEdits,
    skuFields,
  ]);

  const blockedPrecheck = batchPrecheck.filter((item) => item.blocked.length > 0);
  const warnPrecheck = batchPrecheck.filter((item) => !item.blocked.length && item.warnings.length > 0);
  /** 真正会被提交的条目：勾了「跳过发不出去的」就把阻塞项剔掉 */
  const runnableTargets = skipBroken
    ? batchTargets.filter((entry) => !blockedPrecheck.some((item) => item.id === entry.id))
    : batchTargets;

  /**
   * 给还没记过类目的成品补一次「标题 → Temu 类目」，写成 memo（`auto: true`）。
   *
   * memo 是成品库里显示的那一列类目，分组直接读它——所见即所发。
   * 只补缺的：已经匹配过的不再打网关；单条失败就按「没类目」排除，
   * 不让一条 API 抖动把整批拖成弹窗（用户还能单独手动发）。
   */
  const ensureDraftCategories = async (entries: TemuDraftEntry[]) => {
    const memo = localStore.draftCategories();
    const queue = entries.filter((entry) => !(memo[entry.id]?.path?.length));
    if (!queue.length) return;
    const pending = [...queue];
    const worker = async () => {
      for (;;) {
        const entry = pending.shift();
        if (!entry) return;
        try {
          // 属性锚定词优先 + 多查询互验 + 只收可见叶子：宁缺勿错（结论不明就不认领）
          const path = await matchEntryCategoryPath(entry);
          if (path?.length) localStore.rememberDraftCategory(entry.id, path, { auto: true });
        } catch {
          // 匹配接口抖动：这条按「没类目」排除，绝不拿猜的类目硬发
        }
      }
    };
    await Promise.all(Array.from({ length: AUTO_CONCURRENCY }, () => worker()));
    setCategoryMemo(localStore.draftCategories());
  };

  /**
   * 把勾选的成品按**自己匹配到的末级类目**分组，每组找一个末级 catId 对得上的产品模板。
   *
   * 严格按 catId 相等，不按名字碰：中间层同名类目很多（好几个「桌布」），
   * 按名字配会把货发到隔壁类目去。
   */
  const planBatchGroups = (entries: TemuDraftEntry[]) => {
    const memo = localStore.draftCategories();
    const byLeaf = new Map<
      string,
      { path: TemuCategory[]; categoryName: string; entries: TemuDraftEntry[] }
    >();
    let noCategory = 0;
    for (const entry of entries) {
      const path = memo[entry.id]?.path ?? [];
      const leaf = path[path.length - 1];
      if (!leaf) {
        noCategory += 1;
        continue;
      }
      const key = String(leaf.catId);
      const bucket = byLeaf.get(key);
      if (bucket) bucket.entries.push(entry);
      else
        byLeaf.set(key, {
          path,
          categoryName: path.map((item) => categoryName(item)).filter(Boolean).join(" > "),
          entries: [entry],
        });
    }
    const groups: BatchGroup[] = [];
    for (const [leafCatId, bucket] of byLeaf) {
      const template =
        productTemplates.find((item) => {
          const templatePath = item.categoryPath ?? [];
          const templateLeaf = templatePath[templatePath.length - 1];
          return templateLeaf && String(templateLeaf.catId) === leafCatId;
        }) ?? null;
      // 没有模板也先留着这一组：稍后用成品自己的属性估填 + 店铺默认运费/仓库拼一份
      groups.push({
        template,
        categoryPath: bucket.path,
        categoryName: bucket.categoryName,
        entries: bucket.entries,
      });
    }
    // 条数多的组先发：先把大头传上去，用户在倒计时里一眼能看出主次
    groups.sort((a, b) => b.entries.length - a.entries.length);
    return { groups, noCategory };
  };

  /** 店铺级默认值（运费模板 / 仓库 / 父规格）：一次批量里只取一次 */
  const batchDefaultsRef = useRef<{
    freightId: string;
    warehouseId: string;
    colorParentId?: number;
    colorParentName?: string;
    sizeParentId?: number;
    sizeParentName?: string;
  } | null>(null);

  const ensureBatchDefaults = async () => {
    if (batchDefaultsRef.current) return batchDefaultsRef.current;
    const [specsR, freightsR, whR] = await Promise.all([
      temuPublishApi.parentSpecs().catch(() => null),
      temuPublishApi.freightTemplates([SITE_ID]).catch(() => null),
      temuPublishApi.warehouses([SITE_ID]).catch(() => null),
    ]);
    const specs = specsR?.parentSpecDTOS ?? [];
    const freights = freightsR?.freightTemplates ?? [];
    const warehouses = (whR?.warehouseDTOList ?? []).flatMap((group: TemuWarehouseGroup) =>
      (group.validWarehouseList ?? []).filter((item) => !item.warehouseDisable),
    );
    // 仓库：只认 managementType≠3 的（实测类型 3 的仓发部分商品会被拒）。
    // 全都标成 3 时**不退回第一个**：退回等于明知会拒还硬发，整批白跑一趟。
    const warehouse = warehouses.find((item) => item.managementType && item.managementType !== "3") ?? null;
    const colorSpec = specs.find((item) => item.parentSpecName.includes("颜色")) ?? specs[0];
    const sizeSpec = specs.find((item) => item.parentSpecName.includes("尺码")) ?? specs[1];
    batchDefaultsRef.current = {
      freightId: freights[0]?.freightTemplateId ?? "",
      warehouseId: warehouse?.warehouseId ?? "",
      colorParentId: colorSpec?.parentSpecId,
      colorParentName: colorSpec?.parentSpecName,
      sizeParentId: sizeSpec?.parentSpecId,
      sizeParentName: sizeSpec?.parentSpecName,
    };
    return batchDefaultsRef.current;
  };

  /**
   * 没存过模板的类目，按**成品自己的东西**临时拼一份模板，让「点一下就全上架」在
   * 第一次用、或者新类目上也能成立：
   *   类目 = 成品自动匹配出来的路径 / 属性 = 入成品库时估的那套 / 运费+仓库 = 店铺默认。
   *
   * 拼不出来的唯一情况是「必填属性没估全」——那就返回 null，交给弹窗让人配，
   * 绝不带着缺属性的模板硬发（每条都会等网关报错，白跑一趟）。
   */
  const buildAutoTemplate = async (
    group: BatchGroup,
  ): Promise<{ template: ProductTemplate | null; reason: string }> => {
    const leaf = group.categoryPath[group.categoryPath.length - 1];
    if (!leaf) return { template: null, reason: "没有匹配到叶子类目" };
    const first = group.entries[0];
    const prefill = first ? attrPrefills[first.id] : undefined;
    // 估的属性必须是对着这个类目估的；类目变了这份就作废
    const picks = prefill && Number(prefill.catId) === Number(leaf.catId) ? prefill.picks : {};
    try {
      const [attributes, defaults] = await Promise.all([
        temuPublishApi.attributes(leaf.catId),
        ensureBatchDefaults(),
      ]);
      if (!defaults.freightId) return { template: null, reason: "这个店还没有运费模板" };
      if (!defaults.warehouseId) {
        return { template: null, reason: "这个店没有可用于批量发布的仓库（都被标成类型 3）" };
      }
      const missing = missingRequiredNames(visibleProperties(attributes, picks), picks);
      if (missing.length) {
        return { template: null, reason: `必填属性没估全（缺 ${missing.slice(0, 3).join("、")}）` };
      }
      const attrs: Record<string, { vid: number; text: string }> = {};
      Object.entries(picks).forEach(([pid, pick]) => {
        if (pick && (pick.vid > 0 || pick.text.trim())) attrs[pid] = { vid: pick.vid, text: pick.text };
      });
      return {
        template: {
          name: `自动：${categoryName(leaf) || leaf.catName || leaf.catId}`,
          categoryPath: group.categoryPath,
          attrs,
          freightId: defaults.freightId,
          warehouseId: defaults.warehouseId,
          shipmentDays: DEFAULT_SHIPMENT_DAYS,
          origin: "CN",
          sizeTemplates: "",
          isCustom: false,
          isSensitive: false,
          colorParentId: defaults.colorParentId,
          colorParentName: defaults.colorParentName,
          sizeParentId: defaults.sizeParentId,
          sizeParentName: defaults.sizeParentName,
          savedAt: new Date().toLocaleString("zh-CN"),
        },
        reason: "",
      };
    } catch {
      // 属性表拉不到：这一组不自动跑，交回弹窗让人配
      return { template: null, reason: "类目属性表取不到" };
    }
  };

  /** 收起确认单；openDialog=true 时顺手打开手动配置弹窗 */
  const cancelPublishConfirm = (openDialog = false) => {
    setPublishConfirm(null);
    if (openDialog) setBatchOpen(true);
  };

  /**
   * 打开「批量发布」。
   *
   * 没手选模板时：按标题自动匹配类目 → 找对应模板 → 3 秒倒计时后自动开跑；
   * 匹配不到 / 没有对应模板才弹窗。对齐店小秘那种「点一下就全上架」，
   * 但留 3 秒反悔窗口（接口非幂等，发出去收不回来）。
   */
  const openBatchDialog = async () => {
    if (batchState.running) return;
    // 切页前发起的那批可能还在跑（本实例的 state 不知道）：点按钮就拦，别等填完模板才说
    if (batchRunningElsewhere()) {
      setError(
        "上一批仍在提交中（可能由其它页签或切换页面前发起）：请等待其完成，或点击进度条上的「停止」后再提交——并行提交会导致同一批成品重复上架",
      );
      return;
    }
    if (!selected.size) {
      setError("先勾选要发布的产品");
      return;
    }
    setError("");
    // 已经手选过模板 / 现场配置过：尊重用户选择，直接开弹窗，不再自动匹配
    if (productTpl || manualTemplate) {
      setBatchOpen(true);
      return;
    }
    setAutoMatching(true);
    setBatchState({ running: false, text: "正在按标题匹配类目…" });
    try {
      // 每条成品按自己的标题补类目（已有 memo 的不再打网关）
      await ensureDraftCategories(batchTargets);
      const plan = planBatchGroups(batchTargets);
      const notes: string[] = [];
      // 没存过模板的类目：拿成品自己的类目 + 入成品库时估好的属性 + 店铺默认运费/仓库
      // 临时拼一份。这样第一次用、或者遇到新类目也能一键跑，不用每类目先手工建模板。
      let autoEntries = 0;
      let autoFailedEntries = 0;
      const autoReasons = new Set<string>();
      for (const group of plan.groups) {
        if (group.template) continue;
        const auto = await buildAutoTemplate(group);
        if (auto.template) {
          group.template = auto.template;
          autoEntries += group.entries.length;
        } else {
          autoFailedEntries += group.entries.length;
          if (auto.reason) autoReasons.add(auto.reason);
        }
      }
      const ready = plan.groups.filter((group) => group.template);
      if (autoFailedEntries) {
        notes.push(
          `${autoFailedEntries} 条的类目${autoReasons.size ? `（${Array.from(autoReasons).join("；")}）` : ""}需手动配`,
        );
      }
      if (plan.noCategory) notes.push(`${plan.noCategory} 条没匹配到类目`);
      if (!ready.length) {
        setBatchState({
          running: false,
          text: plan.groups.length
            ? "这批的类目还没匹配到可用的属性，请手动配或先在发布页存一份模板"
            : "勾选的成品都没匹配到 Temu 类目，请手动选",
        });
        setBatchOpen(true);
        return;
      }
      setBatchState({ running: false, text: "" });
      // 每组用**自己**的模板预检（模板不同，属性/仓库要求也不同）：能发 0 条就先看预检
      const variantForCheck = variantTemplates.find((item) => item.name === variantTpl) ?? null;
      // 一次遍历：各组可发条数 + 被拦明细（确认单上要能「去补」，得知道是谁、缺什么）
      const runnableCounts: number[] = [];
      const blockedItems: { id: string; title: string; blocked: string[] }[] = [];
      for (const group of ready) {
        let count = 0;
        for (const entry of group.entries) {
          const result = precheckBatchItem(
            entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields),
            group.template as ProductTemplate,
            variantForCheck,
          );
          if (result.blocked.length) {
            blockedItems.push({
              id: entry.id,
              title: entry.title || entry.sku || "（无标题）",
              blocked: result.blocked,
            });
          } else {
            count += 1;
          }
        }
        runnableCounts.push(count);
      }
      const runnable = runnableCounts.reduce((sum, n) => sum + n, 0);
      const total = ready.reduce((sum, group) => sum + group.entries.length, 0);
      if (!runnable) {
        setBatchState({ running: false, text: "这批都有阻塞问题，先看下面的预检" });
        setBatchOpen(true);
        return;
      }
      // 纯猜属性（发布前透明化）+ 必填估不出来的（待人工）：
      // 全自动估填下用户得知道哪些值是编的，发之前扫一眼
      const guessedAttrs: {
        id: string;
        title: string;
        items: Array<{ name: string; value: string }>;
      }[] = [];
      const manualNames = new Set<string>();
      for (const group of ready) {
        for (const entry of group.entries) {
          const prefill = attrPrefills[entry.id];
          for (const name of prefill?.manualNames ?? []) manualNames.add(name);
          if (prefill?.guessedItems?.length) {
            guessedAttrs.push({
              id: entry.id,
              title: entry.title || entry.sku || "（无标题）",
              items: prefill.guessedItems,
            });
          }
        }
      }
      // 认错店是这行最贵的错误：确认单上必须写清发到哪家
      if (!shopNameRef.current) {
        const status = await temuPublishApi.settings().catch(() => null);
        shopNameRef.current =
          status?.shops?.find((item) => item.active)?.mall_name ?? status?.shops?.[0]?.mall_name ?? "";
      }
      setPublishConfirm({
        groups: ready,
        runnable,
        runnableCounts,
        blockedItems,
        total,
        skipBroken,
        note: notes.join("，"),
        // 有类目是「临时拼的模板」时必须说明：属性是估的，不是人核过的
        autoNote: autoEntries
          ? `${autoEntries} 条没存模板，已按成品的类目/属性自动填（属性是估的）`
          : "",
        guessedAttrs,
        manualAttrNames: [...manualNames],
        shopName: shopNameRef.current,
      });
    } finally {
      setAutoMatching(false);
    }
  };

  /**
   * 批量发布：勾选的成品逐条套「产品模板 + 变种模板」→ 组装 → 提交，失败的进失败列表。
   *
   * 两种入口：
   * - 弹窗里手选模板 / 现场配置 → 整批共用一套（用户明确选过，尊重选择）；
   * - 自动匹配 → 传 `plan`，每组用**自己类目**的模板（混类目批次不会被套错类目）。
   */
  const runBatchPublish = async (overrideTemplate?: ProductTemplate, plan?: BatchGroup[]) => {
    // 上一批还在跑（接口非幂等）：不允许再开一批并行提交。
    // 本实例未必看得见那批（切页会卸载组件、state 归零），所以还要查跨实例的运行标记。
    if (batchState.running) return;
    if (batchRunningElsewhere()) {
      setError(
        "上一批仍在提交中（可能由其它页签或切换页面前发起）：请等待其完成，或点击进度条上的「停止」后再提交——并行提交会导致同一批成品重复上架",
      );
      return;
    }
    // 产品模板和「现场配置」二选一：现场配置出来的等价于一份临时模板。
    // override 来自「按标题自动匹配」：那条路不经过 state，模板是直接传进来的
    const template =
      overrideTemplate ??
      productTemplates.find((item) => item.name === productTpl) ??
      manualTemplate;
    // 只跑「有模板」的组：自动拼模板失败的组（必填属性估不全）不在这里硬发
    const groups: BatchGroup[] = (
      plan?.length
        ? plan
        : template
          ? [
              {
                template,
                categoryPath: template.categoryPath ?? [],
                categoryName: (template.categoryPath ?? [])
                  .map((item) => item.catName)
                  .filter(Boolean)
                  .join(" > "),
                entries: batchTargets,
              },
            ]
          : []
    ).filter((group) => Boolean(group.template));
    if (!groups.length) {
      setError("先选一个产品模板，或在下面「现场配置」里把类目/属性/运费模板/仓库填完");
      return;
    }
    // 预检要用「这条真正要用的模板」重算。
    // 自动匹配那条路不经过 state，state 里的 runnableTargets 是按「还没选模板」算的，
    // 会把这批全判成阻塞 —— 直接复用就会变成「一条都发不出去」。
    const variant = variantTemplates.find((item) => item.name === variantTpl) ?? null;
    const tasks: BatchTask[] = groups.flatMap((group, groupIndex) => {
      const groupTemplate = group.template;
      if (!groupTemplate) return [];
      return (
        skipBroken
          ? group.entries.filter(
              (entry) =>
                precheckBatchItem(
                  entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields),
                  groupTemplate,
                  variant,
                ).blocked.length === 0,
            )
          : group.entries
      ).map((entry) => ({
        entry,
        template: groupTemplate,
        categoryLabel: group.categoryName,
        groupIndex,
      }));
    });
    const selectedCount = new Set(groups.flatMap((group) => group.entries.map((item) => item.id))).size;
    const blockedCount = selectedCount - tasks.length;
    if (!tasks.length) {
      setError(
        selectedCount
          ? `勾选的 ${selectedCount} 条都有阻塞问题（见上面的预检），请先按原因修正，或关闭「跳过未通过预检的条目」`
          : "先勾选要发布的产品",
      );
      return;
    }
    setBatchOpen(false);

    batchAbortRef.current = false;
    writeBatchStore(BATCH_STOP_KEY, "");
    writeBatchStore(BATCH_RUN_KEY, String(Date.now()));
    const batchStartedAt = Date.now();
    setBatchState({ running: true, text: `0/${tasks.length}`, done: 0, total: tasks.length, startedAt: batchStartedAt });
    setBatchSkipped([]);
    let ok = 0;
    let fail = 0;
    let skipped = 0;
    // 批量提交的 warnings（库存 0、标题含中文、详情图尺寸兜底…）不能静默丢掉：
    // 一条一条弹窗太吵，这里汇总条数 + 头两条，完整内容让用户去发布页看。
    let warned = 0;
    const warnSamples: string[] = [];
    const publishedIds: string[] = [];
    /** 已处理掉的条目（发出去了 / 判定重复）：中止后靠它只摘这些，剩下的保留勾选 */
    const handledIds: string[] = [];
    let aborted = false;
    let crashed = "";
    try {
      for (const [index, task] of tasks.entries()) {
        const { entry, template: itemTemplate } = task;
        // 用户点了「停止」：当前这条发完就收工，把已完成的数字如实报出去
        if (batchAbortRef.current || batchStopRequested()) {
          aborted = true;
          break;
        }
        // 心跳：别的页签 / 切页回来的实例靠它判断「这批还活着」
        writeBatchStore(BATCH_RUN_KEY, String(Date.now()));
        // 标题可能压根没有（成品只存了 subtitle）：直接 .slice 会把整批炸在循环外
        const label = (entry.title || entry.sku || "（无标题）").slice(0, 16);
        // 多批时要把「第几批」显示出来：混类目批次一条条换模板，不然数字跳得很莫名
        const groupText = groups.length > 1 ? ` · 第 ${task.groupIndex + 1}/${groups.length} 批` : "";
        setBatchState({
          running: true,
          text: `${index + 1}/${tasks.length}${groupText} · ${label}`,
          done: index,
          total: tasks.length,
          startedAt: batchStartedAt,
        });
        try {
          // 「组装 + 提交」整体算一次尝试：组装里有图片上传（每张都过网关），
          // 它和提交一样会被网络抖动打中，所以重试必须包住整段，不能只包 publish。
          // 图片有 imageCache（按 源图+形状 缓存），重试不会重复上传。
          const runOnce = async () => {
            const draft = await buildDraftForPublish(
              entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields),
              itemTemplate,
              variant,
            );
            return temuPublishApi.publish(draft);
          };
          let result: Awaited<ReturnType<typeof temuPublishApi.publish>>;
          try {
            result = await runOnce();
          } catch (first) {
            // 网络抖动 / 网关超时 / 限流：同一条重试一次大概率就过。
            // 业务拒绝和「停止」不重试；万一首次其实已上架，台账的「重复提交」会挡下来。
            if (!isTransientPublishError(first) || batchAbortRef.current || batchStopRequested()) {
              throw first;
            }
            setBatchState((current) => ({
              ...current,
              text: `${index + 1}/${tasks.length}${groupText} · ${label} · 网络抖动，2 秒后重试一次`,
            }));
            await new Promise((resolve) => setTimeout(resolve, 2000));
            if (batchAbortRef.current || batchStopRequested()) throw first;
            result = await runOnce();
          }
          const goodsId = pickGoodsId(result.result);
          if (goodsId) publishedIds.push(goodsId);
          if (result.warnings?.length) {
            warned += 1;
            for (const text of result.warnings) {
              if (warnSamples.length < 2 && !warnSamples.includes(text)) warnSamples.push(text);
            }
          }
          // 批量发布用的是这一条所属模板的类目：记到这条成品上，列表里就能看到类目路径
          localStore.rememberDraftCategory(entry.id, itemTemplate.categoryPath);
          handledIds.push(entry.id);
          ok += 1;
        } catch (cause) {
          const reasonText = errorMessage(cause);
          // 台账挡下的重复提交：这条大概率已经在店铺里了，不算失败、也不进失败历史
          if (/重复提交/.test(reasonText)) {
            skipped += 1;
            handledIds.push(entry.id);
            setBatchSkipped((current) => [...current, entry.title || entry.sku || "（无标题）"]);
            continue;
          }
          fail += 1;
          const parsed = parsePublishError(cause);
          const price = entry.declared_price == null ? "" : String(entry.declared_price);
          localStore.addFailure({
            id: `${Date.now()}-${index}`,
            draftTitle: entry.title,
            image: entry.main_image,
            siteLabel: "美国站",
            categoryLabel: itemTemplate.categoryPath.map((item) => item.catName).join(" > "),
            skuLabel: entry.sku || "",
            priceLabel: price ? `CNY ${price}` : "",
            at: new Date().toLocaleString("zh-CN"),
            reason: parsed.reason,
            traceId: parsed.traceId,
            // 带上重试要用的字段 + 批量用的类目，否则「重试」回填不出类目，只会再失败一次
            prefill: {
              ...entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields),
              categoryPath: categoryMemo?.[entry.id]?.path ?? itemTemplate.categoryPath,
            },
          });
        }
      }
    } catch (cause) {
      // 循环本身炸了（localStorage 写满、成品字段缺失…）：必须把 running 放掉。
      // 否则界面永远停在「批量发布中」，「批量发布」按钮和弹窗一起锁死，只能刷新页面。
      crashed = errorMessage(cause) || "未知错误";
    } finally {
      // 批次结束（跑完 / 中止 / 中断）都要把跨实例标记清掉，否则下次开批会被自己拦住
      writeBatchStore(BATCH_RUN_KEY, "");
      writeBatchStore(BATCH_STOP_KEY, "");
      const skippedText = skipped ? `，跳过 ${skipped} 条（24 小时内提交过）` : "";
      const warnText = warned
        ? `，${warned} 条有提示（${warnSamples.join("；")}${warned > 1 ? "…" : ""}）`
        : "";
      const idText = publishedIds.length
        ? `，商品 id ${publishedIds.slice(0, 3).join("、")}${publishedIds.length > 3 ? "…" : ""}`
        : "";
      // 中止 / 预检跳过 / 中途炸掉都要说清「还有多少条没发」：
      // 不然用户只看到"完成"，以为整批都处理过了
      const restCount = tasks.length - ok - fail - skipped;
      const restText = restCount > 0 ? `，还剩 ${restCount} 条未发` : "";
      const blockedText = blockedCount ? `，预检跳过 ${blockedCount} 条` : "";
      const groupText = groups.length > 1 ? `，分 ${groups.length} 批（按类目）` : "";
      setBatchState({
        running: false,
        text: crashed
          ? `中断：${crashed}（已成功 ${ok} 条，失败 ${fail} 条${restText}）`
          : `${aborted ? "已停止" : "完成"}：成功 ${ok} 条${idText}${skippedText}，失败 ${fail} 条${groupText}${blockedText}${warnText}${aborted ? restText : ""}（失败原因见发布页列表）`,
      });
      if (aborted || crashed) {
        // 中止 / 中断时只摘掉「已经处理掉的」，没发的保留勾选：用户点一下就能接着发
        const done = new Set(handledIds);
        setSelected((current) => new Set([...current].filter((id) => !done.has(id))));
      } else if (ok > 0) {
        // 整批跑完：成功的已从成品库发出去了，清空勾选避免误点又提交一遍
        setSelected(new Set());
      }
      setProductTemplates(localStore.productTemplates());
      void load();
    }
  };

  const applyBulkField = (field: BulkField, value: string) => {
    const ids = selectedIds();
    if (!ids.length) return;
    const next = { ...edits };
    ids.forEach((id) => {
      next[id] = { ...(next[id] || {}), [field]: value } as TemuDraftEdit;
    });
    setEdits(next);
    saveMap(scoped(DRAFT_EDITS_KEY), next);
  };

  // 备注 / 删除走应用内弹窗，不用 window.prompt / window.confirm：
  // 原生弹窗样式跟工作台完全不搭，而且它在 WebView 里可能被宿主禁用
  // （禁用时 prompt 返回 null、confirm 返回 false，功能静默失效）。
  const bulkRemark = () => {
    const ids = selectedIds();
    if (!ids.length) return;
    setRemarkTargets(ids);
    setRemarkText("");
  };

  const confirmBulkRemark = () => {
    const text = remarkText.trim();
    if (!text) {
      setRemarkTargets([]);
      return;
    }
    const next = { ...remarks };
    remarkTargets.forEach((id) => {
      next[id] = text;
    });
    setRemarks(next);
    saveMap(scoped(DRAFT_REMARKS_KEY), next);
    setRemarkTargets([]);
    setRemarkText("");
  };

  const bulkDelete = () => {
    const ids = selectedIds();
    if (!ids.length) return;
    setDeleteTargets(ids);
  };

  const confirmBulkDelete = () => {
    const next = Array.from(new Set([...hidden, ...deleteTargets]));
    setHidden(next);
    saveMap(scoped(DRAFT_HIDDEN_KEY), next);
    setSelected(new Set());
    setDeleteTargets([]);
  };

  const restoreHidden = () => {
    setHidden([]);
    saveMap(scoped(DRAFT_HIDDEN_KEY), []);
  };

  const moveCategory = (category: string) => {
    const ids = selectedIds();
    if (!ids.length) return;
    const next = { ...catOf };
    ids.forEach((id) => {
      if (category) next[id] = category;
      else delete next[id];
    });
    setCatOf(next);
    saveMap(scoped(DRAFT_CATS_KEY) + ":map", next);
  };

  const addCategory = (category: string) => {
    if (!category || categories.includes(category)) return;
    const next = [...categories, category];
    setCategories(next);
    saveMap(scoped(DRAFT_CATS_KEY), next);
  };

  const openEditor = (entry: TemuDraftEntry) => {
    setEditing(entry);
    setEditForm({
      title: entry.title || "",
      sku: entry.sku || "",
      declared_price: numericText(entry.declared_price),
      suggested_price: numericText(entry.suggested_price),
      // 库存原样带入（0 也是有效值：先建品后补库存）；只有真的没值才留空
    stock: numericText(entry.stock),
      length_cm: numericText(entry.length_cm),
      width_cm: numericText(entry.width_cm),
      height_cm: numericText(entry.height_cm),
      weight_g: numericText(entry.weight_g),
    });
  };

  const saveEdit = () => {
    if (!editing) return;
    const next = { ...edits, [editing.id]: editForm };
    setEdits(next);
    try {
      window.localStorage.setItem(scoped(DRAFT_EDITS_KEY), JSON.stringify(next));
    } catch {
      setError("本机保存失败（浏览器存储不可用），修改只在本次会话有效");
    }
    setEditing(null);
  };

  const resetEdit = () => {
    if (!editing) return;
    const next = { ...edits };
    delete next[editing.id];
    setEdits(next);
    try {
      window.localStorage.setItem(scoped(DRAFT_EDITS_KEY), JSON.stringify(next));
    } catch {
      // 忽略：重置只影响本机展示
    }
    setEditing(null);
  };

  const toggleSelect = (id: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const allSelected = entries.length > 0 && entries.every((entry) => selected.has(entry.id));
  const toggleSelectAll = () =>
    setSelected(allSelected ? new Set() : new Set(entries.map((entry) => entry.id)));

  return (
    <div className="temu-publish-page">
      <header className="temu-library-head">
        <div className="temu-library-title">
          <p className="eyebrow">PRODUCT LIBRARY</p>
          <h1>成品库</h1>
          <p>AI 处理、POD 定制与直链采集的成品都在这里。成功发布过的会自动移出，可在「发布历史」回看。</p>
        </div>

        {/* 分类筛选做成统计卡：一眼看到各类有多少条，点一下就筛 */}
        <div className="temu-library-stats" role="tablist" aria-label="成品来源筛选">
          {(
            [
              // counts 也要兜：接口回 `{}`（网关吞错 / 老版本没有这个字段）时
              // data 存在但 data.counts 是 undefined，`data?.counts.total` 照样抛，
              // 整个成品库白屏。
              ["all", "全部", data?.counts?.total ?? 0, ""],
              ["ai", "AI 处理", data?.counts?.ai ?? 0, "ai"],
              ["pod", "POD", data?.counts?.pod ?? 0, "pod"],
              // 直链采集：草稿池「直接上架」进来的成品，没跑 AI，用的是采集原图
              ["direct", "直链采集", data?.counts?.direct ?? 0, "direct"],
            ] as Array<[Filter, string, number, string]>
          ).map(([key, label, count, tone]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={filter === key}
              className={`temu-library-stat${tone ? ` is-${tone}` : ""}${filter === key ? " is-active" : ""}`}
              onClick={() => {
                setFilter(key);
                goPage(1);
                // 切筛选清空勾选：勾选数与「当前页可见待发布条数」必须一致，
                // 否则批量发布只发可见的那些，界面上的数字会误导人
                setSelected(new Set());
              }}
            >
              <span>{label}</span>
              <strong>{count}</strong>
            </button>
          ))}
        </div>

        <button
          type="button"
          className={`temu-library-failed-toggle${onlyFailed ? " is-active" : ""}`}
          aria-pressed={onlyFailed}
          title="按本机失败记录筛选：只显示发布失败过的成品"
          onClick={() => {
            setOnlyFailed((current) => !current);
            setSelected(new Set());
          }}
        >
          失败过 {failedCount}
        </button>

        <button
          type="button"
          className={`temu-library-failed-toggle${onlyManual ? " is-active" : ""}`}
          aria-pressed={onlyManual}
          title="待人工处理：类目没配上、或必填属性估不出来的 —— 发之前必须人动手"
          onClick={() => {
            setOnlyManual((current) => !current);
            setSelected(new Set());
          }}
        >
          待人工 {manualIds.size}
        </button>

        {onlyManual && manualIds.size > 0 && !wizard ? (
          <button
            type="button"
            className="temu-btn temu-btn-sm temu-btn-primary"
            title="逐条过一遍要人工处理的成品：补完一条自动跳下一条，补完直达批量发布"
            onClick={() =>
              setWizard({
                ids: entries.filter((entry) => manualIds.has(entry.id)).map((entry) => entry.id),
                index: 0,
              })
            }
          >
            逐条补完（{manualIds.size}）
          </button>
        ) : null}

        <div className="temu-library-head-actions">
          <button
            type="button"
            className="temu-btn"
            title="产品模板、属性估填、失败台账等本机数据：导出带走或从备份恢复"
            onClick={() => setBackupOpen(true)}
          >
            导出 / 导入备份
          </button>
          {onOpenHistory ? (
            <button type="button" className="temu-btn" onClick={onOpenHistory}>
              发布历史
            </button>
          ) : null}
          <button type="button" className="temu-btn" onClick={() => void load(true)} disabled={loading}>
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button type="button" className="temu-btn temu-btn-primary" onClick={() => onCreateProduct?.()}>
            创建产品
          </button>
        </div>
      </header>

      {backupOpen ? (
        <BackupDialog
          onClose={() => setBackupOpen(false)}
          onImported={() => {
            setProductTemplates(localStore.productTemplates());
            setVariantTemplates(localStore.variantTemplates());
            void load(true);
          }}
        />
      ) : null}

      {wizard
        ? (() => {
            const entry = entries.find((item) => item.id === wizard.ids[wizard.index]);
            const position = Math.min(wizard.index + 1, wizard.ids.length);
            const manualNames = entry ? (attrPrefills[entry.id]?.manualNames ?? []) : [];
            const reasons = entry
              ? [
                  categoryMemo[entry.id]?.path?.length ? "" : "缺类目",
                  manualNames.length ? `属性待填：${manualNames.join("、")}` : "",
                ].filter(Boolean)
              : [];
            return (
              <div className="temu-manual-wizard">
                <strong>
                  待人工向导 {position}/{wizard.ids.length}
                </strong>
                {entry ? (
                  <>
                    <span className="temu-manual-wizard-title" title={entry.title}>
                      {entry.title || "（无标题）"}
                    </span>
                    <span className="temu-muted">{reasons.join(" · ") || "已补完，自动跳下一条"}</span>
                    <div className="temu-manual-wizard-actions">
                      <button
                        type="button"
                        className="temu-btn temu-btn-sm temu-btn-primary"
                        title="打开这条成品的整表预填：换类目、补必填属性，补完切回来自动跳下一条"
                        onClick={() =>
                          onUseDraft(
                            entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields),
                          )
                        }
                      >
                        去补这条
                      </button>
                      <button type="button" className="temu-btn temu-btn-sm" onClick={advanceWizard}>
                        跳过
                      </button>
                      <button
                        type="button"
                        className="temu-btn temu-btn-sm"
                        onClick={() => setWizard(null)}
                      >
                        退出向导
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <span className="temu-muted">这条已不在当前列表（被删或刷新掉了）</span>
                    <div className="temu-manual-wizard-actions">
                      <button type="button" className="temu-btn temu-btn-sm" onClick={advanceWizard}>
                        跳过
                      </button>
                      <button
                        type="button"
                        className="temu-btn temu-btn-sm"
                        onClick={() => setWizard(null)}
                      >
                        退出向导
                      </button>
                    </div>
                  </>
                )}
              </div>
            );
          })()
        : null}

      {error && (
        <div className="temu-alert" role="alert">
          <span>{error}</span>
          <button type="button" onClick={() => setError("")}>关闭</button>
        </div>
      )}

      {data && data.warnings.length > 0 && (
        <ul className="temu-warnings">
          {data.warnings.map((warning) => (
            <li key={warning}>{warning}</li>
          ))}
        </ul>
      )}

      <section className="temu-card">
        <div className="temu-library-toolbar">
          <TemuDraftBulkBar
            selectedCount={selected.size}
            totalCount={totalCount}
            hiddenCount={hidden.length}
            categories={categories}
            onApplyField={applyBulkField}
            onBatchEdit={() => setBatchEditOpen(true)}
            onBatchImages={() => setBatchImageOpen(true)}
            onRemark={bulkRemark}
            onDelete={bulkDelete}
            onMoveCategory={moveCategory}
            onAddCategory={addCategory}
            onRestoreHidden={restoreHidden}
            canBatchPublish={Boolean(productTpl)}
            batchRunning={batchState.running}
            templateCount={productTemplates.length + variantTemplates.length}
            onBatchPublish={openBatchDialog}
            onPickTemplate={setPicker}
            onClearSelection={() => setSelected(new Set())}
          />
          <select
            className="temu-input temu-draft-sort"
            value={sortKey}
            aria-label="排序方式"
            onChange={(event) => setSortKey(event.target.value as typeof sortKey)}
          >
            <option value="default">排序：默认</option>
            <option value="title">排序：标题 A→Z</option>
            <option value="updated">排序：最近更新</option>
          </select>
          <label className="temu-draft-search">
            <input
              className="temu-input"
              value={queryInput}
              onChange={(event) => setQueryInput(event.target.value)}
              placeholder="搜标题 / 货号 / 类目"
              aria-label="搜索成品"
            />
            {queryInput ? (
              <button
                type="button"
                className="temu-link"
                onClick={() => {
                  setQueryInput("");
                  setQuery("");
                  setPage(1);
                }}
              >
                清空
              </button>
            ) : null}
          </label>
        </div>


          {(batchState.running || batchState.text) && (
            <div className="temu-batch-progress-wrap">
            <p className="temu-batch-progress">
              {batchState.running ? "批量发布中：" : ""}
              {batchState.text}
              {batchState.running && batchState.total ? (
                (() => {
                  const percent = Math.round(((batchState.done ?? 0) / batchState.total) * 100);
                  return (
                    <span className="temu-batch-progress-summary">
                      （{percent}%{batchEtaText(batchState)}）
                    </span>
                  );
                })()
              ) : null}
              {batchState.running ? (
                <button
                  type="button"
                  className="temu-batch-stop"
                  onClick={() => {
                    // 只置标志：当前这已经在提交的路上，硬中断会留下一半状态
                    batchAbortRef.current = true;
                    writeBatchStore(BATCH_STOP_KEY, "1");
                    setBatchState((current) => ({
                      ...current,
                      text: `${current.text} · 正在停止（当前这条发完就停）`,
                    }));
                  }}
                >
                  停止
                </button>
              ) : null}
            </p>
            {batchState.running && batchState.total ? (
              <div
                className="temu-batch-progress-track"
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={batchState.total}
                aria-valuenow={batchState.done ?? 0}
              >
                <span
                  style={{
                    width: `${Math.round(((batchState.done ?? 0) / batchState.total) * 100)}%`,
                  }}
                />
              </div>
            ) : null}
            </div>
          )}

          {/*
            发布确认单：按每条成品自己的类目分组、每组配一个模板，**手点「确认发布」才跑**。
            接口非幂等，以前的 3 秒倒计时手一抖就真上架了，这里改成显式确认。
          */}
          {publishConfirm &&
            createPortal(
              <div className="temu-edit-backdrop" onClick={() => cancelPublishConfirm(false)}>
                <div
                  className="temu-edit-dialog temu-batch-confirm"
                  role="dialog"
                  aria-modal="true"
                  aria-label="确认发布"
                  onClick={(event) => event.stopPropagation()}
                >
                  <header className="temu-edit-head">
                    <div>
                      <strong>确认发布</strong>
                      <span>
                        将提交到「{publishConfirm.shopName || "当前店铺"}」，发出去收不回来
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => cancelPublishConfirm(false)}
                      aria-label="关闭"
                    >
                      ×
                    </button>
                  </header>

                  <div className="temu-batch-body">
                    <ul className="temu-batch-confirm-list">
                      {publishConfirm.groups.map((group, groupIndex) => {
                        const leafName = group.categoryName.split(" > ").pop() || group.categoryName;
                        const groupRunnable = publishConfirm.runnableCounts[groupIndex] ?? group.entries.length;
                        return (
                          <li key={group.categoryName}>
                            <b>{leafName}</b>
                            <span>
                              {group.entries.length} 条
                              {groupRunnable < group.entries.length ? `（可发 ${groupRunnable}）` : ""}
                            </span>
                            <em>模板「{group.template?.name ?? "自动"}」</em>
                          </li>
                        );
                      })}
                    </ul>
                    {/*
                      数字必须和「点下去真会提交几条」一致：
                      跳过发不出去的=只发预检过的；关掉开关=组里全部硬发。
                      被预检拦下的条数无论哪种情况都要说清，不然分组行加起来对不上总数。
                    */}
                    <p className="temu-batch-confirm-total">
                      共发 <b>{publishConfirm.skipBroken ? publishConfirm.runnable : publishConfirm.total}</b> 条
                      {publishConfirm.groups.length > 1
                        ? `，按类目分 ${publishConfirm.groups.length} 批依次提交`
                        : ""}
                    </p>
                    {publishConfirm.total > publishConfirm.runnable ? (
                      publishConfirm.skipBroken ? (
                        <p className="temu-muted">
                          另有 {publishConfirm.total - publishConfirm.runnable}{" "}
                          条没过预检，会跳过不发（原因看上面的预检）
                          {publishConfirm.blockedItems.some((item) =>
                            item.blocked.some((reason) => precheckFixTarget(reason)),
                          ) ? (
                            <button
                              type="button"
                              className="temu-link"
                              onClick={() => {
                                const items = publishConfirm.blockedItems;
                                setPublishConfirm(null);
                                openFix(items);
                              }}
                              title="仅列出未通过预检的条目以便修正，缺失项将高亮显示"
                            >
                              去补
                            </button>
                          ) : null}
                        </p>
                      ) : (
                        <p className="temu-confirm-warn">
                          其中 {publishConfirm.total - publishConfirm.runnable}{" "}
                          条未通过预检也将提交，预计会失败并记入「发布历史」
                        </p>
                      )
                    ) : null}
                    {publishConfirm.autoNote ? (
                      <p className="temu-confirm-warn">{publishConfirm.autoNote}</p>
                    ) : null}
                    {/*
                      全自动估填的透明化：哪些属性是编的，发之前亮出来。
                      不拦截（全自动语义），但「去核对」一键能把那条打开发布页核对。
                    */}
                    {publishConfirm.guessedAttrs.length > 0 ? (
                      <details className="temu-batch-confirm-guess">
                        <summary>
                          属性为自动推测，共{" "}
                          {publishConfirm.guessedAttrs.reduce(
                            (sum, item) => sum + item.items.length,
                            0,
                          )}{" "}
                          项（{publishConfirm.guessedAttrs.length} 条）——提交前请核对
                        </summary>
                        <ul>
                          {publishConfirm.guessedAttrs.map((row) => (
                            <li key={row.id}>
                              <span className="temu-batch-confirm-guess-title">{row.title}</span>
                              <span className="temu-muted">
                                {row.items.map((item) => `${item.name}=${item.value}`).join("、")}
                              </span>
                              <button
                                type="button"
                                className="temu-link"
                                title="打开发布页核对这条的属性，改完再回来发"
                                onClick={() => {
                                  const target = entries.find((entry) => entry.id === row.id);
                                  setPublishConfirm(null);
                                  if (target) {
                                    onUseDraft(
                                      entryPrefill(
                                        target,
                                        categoryMemo,
                                        attrPrefills,
                                        imageEdits,
                                        skuFields,
                                      ),
                                    );
                                  }
                                }}
                              >
                                去核对
                              </button>
                            </li>
                          ))}
                        </ul>
                      </details>
                    ) : null}
                    {publishConfirm.manualAttrNames.length > 0 ? (
                      <p className="temu-confirm-warn">
                        有必填属性估不出来（
                        {publishConfirm.manualAttrNames.slice(0, 3).join("、")}
                        {publishConfirm.manualAttrNames.length > 3 ? "…" : ""}
                        ），发会被拒 —— 先「去核对」补上
                      </p>
                    ) : null}
                    {publishConfirm.note ? (
                      <p className="temu-muted">已跳过：{publishConfirm.note}</p>
                    ) : null}
                    <p className="temu-muted">
                      逐条提交，中途某条失败只跳过它、原因进「发布历史」；同一条成品 24 小时内重复提交会被拦一次。
                    </p>
                  </div>

                  <footer className="temu-edit-foot">
                    <button
                      type="button"
                      className="temu-btn"
                      onClick={() => cancelPublishConfirm(false)}
                    >
                      取消
                    </button>
                    <div>
                      <button
                        type="button"
                        className="temu-btn"
                        onClick={() => cancelPublishConfirm(true)}
                      >
                        手动配
                      </button>
                      <button
                        type="button"
                        className="temu-btn temu-btn-primary"
                        onClick={() => {
                          const groups = publishConfirm.groups;
                          setPublishConfirm(null);
                          void runBatchPublish(undefined, groups);
                        }}
                      >
                        确认发布（
                        {publishConfirm.skipBroken ? publishConfirm.runnable : publishConfirm.total} 条）
                      </button>
                    </div>
                  </footer>
                </div>
              </div>,
              document.body,
            )}

          {batchSkipped.length > 0 && (
            <p className="temu-muted">
              已跳过（24 小时内提交过，确认要重复上架请回发布页单条发）：
              {batchSkipped.slice(0, 3).map((title) => title.slice(0, 20)).join("、")}
              {batchSkipped.length > 3 ? ` 等 ${batchSkipped.length} 条` : ""}
            </p>
          )}



          {picker && (
            <div className="temu-template-picker">
              <div className="temu-template-picker-head">
                <strong>{picker === "product" ? "选择产品模板" : "选择变种模板"}</strong>
                <button type="button" className="temu-link" onClick={() => setPicker(null)}>
                  关闭
                </button>
              </div>
              {picker === "product" ? (
                productTemplates.length === 0 ? (
                  <p className="temu-muted">还没有产品模板：去「发布商品」页填好类目属性后点「存为产品模板」。</p>
                ) : (
                  productTemplates.map((item) => (
                    <button
                      key={item.name}
                      type="button"
                      className={productTpl === item.name ? "is-picked" : ""}
                      onClick={() => {
                        setProductTpl(item.name);
                        setPicker(null);
                      }}
                    >
                      {item.name}
                      <em>{item.savedAt}</em>
                    </button>
                  ))
                )
              ) : variantTemplates.length === 0 ? (
                <p className="temu-muted">还没有变种模板：去「发布商品」页填好颜色/尺码后点「存为变种模板」。</p>
              ) : (
                variantTemplates.map((item) => (
                  <button
                    key={item.name}
                    type="button"
                    className={variantTpl === item.name ? "is-picked" : ""}
                    onClick={() => {
                      setVariantTpl(item.name);
                      setPicker(null);
                    }}
                  >
                    {item.name}
                    <em>
                      {item.colorsText} × {item.sizesText}
                    </em>
                  </button>
                ))
              )}
            </div>
          )}

        {entries.length === 0 ? (
          // 首次进入（还没拿到过任何数据）先铺骨架：原来只有一行「正在读取成品…」，
          // 聚合要跑 8 个任务的预览（约 1 秒），这行小字看着像没反应，
          // 而且 data 为 null 时 loading 初值还是 false，会先闪一下「暂无可用成品」。
          !data ? (
            <div className="temu-draft-skeleton" aria-busy="true" aria-live="polite">
              {[0, 1, 2, 3, 4, 5].map((row) => (
                <div className="temu-draft-skeleton-row" key={row}>
                  <span className="temu-skel is-thumb" />
                  <span className="temu-skel is-title" />
                  <span className="temu-skel is-mid" />
                  <span className="temu-skel is-mid is-short" />
                  <span className="temu-skel is-num" />
                </div>
              ))}
              <p className="temu-muted">正在聚合 AI 处理与 POD 成品…</p>
            </div>
          ) : (
            <p className="temu-empty">
              {query
                ? `没有匹配「${query}」的成品：换个关键字，或清空搜索看全部。`
                : hidden.length > 0
                  ? `当前页的 ${hidden.length} 条都被本机隐藏了，翻页或点「恢复隐藏」查看。`
                  : "暂无可用成品：先完成一批 AI 处理或 POD 生成。"}
            </p>
          )
        ) : (
          // 翻页时保留上一页内容并压暗，避免整块塌成「加载中」闪一下
          <div className={`temu-draft-table-wrap${loading ? " is-loading" : ""}`}>
            <table className="temu-draft-table">
              <thead>
                <tr>
                  <th className="col-check">
                    <input type="checkbox" checked={allSelected} onChange={toggleSelectAll} aria-label="全选成品" />
                  </th>
                  <th className="col-image">图片</th>
                  <th className="col-title">产品</th>
                  <th className="col-cat" title="Temu 类目：发布前须选择至叶子类目，否则无法提交">
                    Temu 类目
                  </th>
                  <th className="col-sku">货号</th>
                  <th
                    className="col-price"
                    title="单位是元。发布时系统自动换算成 Temu 要的「分」；没在预览里改过的价按导出表同一规则给出：成本 × 4，下限 ¥150"
                  >
                    申报价
                  </th>
                  <th className="col-stock" title="库存 0 也能建品，只是不可售">
                    库存
                  </th>
                  <th className="col-spec" title="长 / 宽 / 高（cm）与重量（g）；缺失将导致平台驳回">
                    尺寸 · 重量
                  </th>
                  <th
                    className="col-ready"
                    title="成品自身信息是否完整；产品属性与能否发布无关，需在发布页填写"
                  >
                    成品字段
                  </th>
                  <th className="col-time">更新</th>
                  <th className="col-actions">操作</th>
                </tr>
              </thead>
              <tbody>
                {sortedEntries.map((entry) => (
                  <tr key={entry.id} className={selected.has(entry.id) ? "is-selected" : ""}>
                    <td className="col-check">
                      <input
                        type="checkbox"
                        checked={selected.has(entry.id)}
                        onChange={() => toggleSelect(entry.id)}
                        aria-label={`选择 ${entry.title || "成品"}`}
                      />
                    </td>
                    <td className="col-image">
                      <span className="temu-draft-thumb-wrap">
                        <DraftThumb
                          path={entry.main_image || entry.images[0]}
                          alt={entry.title || "成品图"}
                          onPreview={(src, alt) => setPreview({ src, alt })}
                        />
                        {/* 角标「+N」= 除了这张缩略图还有 N 张（轮播 + 详情合集）。
                            鼠标悬浮缩略图会放大并隐藏它，所以这里补个 title 说明。 */}
                        {entry.images.length > 1 ? (
                          <span
                            className="temu-draft-more"
                            title={`共 ${entry.images.length} 张图（轮播 + 详情），另有 ${entry.images.length - 1} 张`}
                          >
                            +{entry.images.length - 1}
                          </span>
                        ) : null}
                      </span>
                    </td>
                    <td className="col-title">
                      <p className="temu-draft-title" title={entry.title}>
                        {entry.title || "（无标题）"}
                      </p>
                      <span className={`temu-draft-source ${entry.source}`}>
                        {sourceLabelOf(entry.source)}
                      </span>
                      {isFailedEntry(entry) ? (
                        <span className="temu-draft-failed" title="这条成品发布失败过：点「编辑」进去改完再发">
                          失败过
                        </span>
                      ) : null}
                      {entry.variant_count && entry.variant_count > 1 ? (
                        <span className="temu-draft-variants">· {entry.variant_count} 个变体</span>
                      ) : null}
                      {catOf[entry.id] ? (
                        <span className="temu-draft-cat">「{catOf[entry.id]}」</span>
                      ) : null}
                      {remarks[entry.id] ? (
                        <span className="temu-draft-remark">备注：{remarks[entry.id]}</span>
                      ) : null}
                    </td>
                    <td className="col-cat">
                      {(() => {
                        const state = categoryState(entry, categoryMemo);
                        const label = siteCategoryLabel(entry, categoryMemo);
                        return (
                          <>
                            <small
                              className={
                                state === "picked"
                                  ? "is-picked"
                                  : state === "auto"
                                    ? "is-auto"
                                    : state === "draft"
                                      ? "is-draft"
                                      : "is-missing"
                              }
                              title={
                                state === "picked"
                                  ? label
                                  : state === "auto"
                                    ? `按标题自动匹配的类目：${label}（仅供参考，提交前请确认）`
                                    : state === "draft"
                                      ? `成品自带的分类：${label}（不是 Temu 类目，发布时还要选一次）`
                                      : "还没选 Temu 类目，发布前必须选到叶子类目"
                              }
                            >
                              {state === "picked"
                                ? label
                                : state === "auto"
                                  ? label
                                  : state === "draft"
                                    ? `成品分类：${label}`
                                    : label}
                            </small>
                            <em className="temu-draft-site">美国站</em>
                          </>
                        );
                      })()}
                    </td>
                    <td className="col-sku">
                      {entry.sku ? (
                        <code>{entry.sku}</code>
                      ) : (
                        <span className="temu-draft-missing">未填</span>
                      )}
                    </td>
                    <td className="col-price">
                      {(() => {
                        const price = Number(entry.declared_price);
                        if (!Number.isFinite(price) || price <= 0) {
                          return <span className="temu-draft-missing">未填</span>;
                        }
                        return <strong>¥{price.toFixed(2)}</strong>;
                      })()}
                    </td>
                    <td className="col-stock">
                      {(() => {
                        const stock = Number(entry.stock);
                        if (!Number.isFinite(stock)) return <span className="temu-draft-missing">—</span>;
                        if (stock <= 0) {
                          return <span className="is-zero" title="0 库存仍可建品，但在店里是不可售状态">0</span>;
                        }
                        return <strong>{stock}</strong>;
                      })()}
                    </td>
                    <td className="col-spec">
                      <em>{specSummary(entry)}</em>
                    </td>
                    <td className="col-ready">
                      {(() => {
                        const missing = draftMissingFields(entry, categoryMemo);
                        const leafForEntry = leafCatIdOf(categoryMemo[entry.id]?.path);
                        const prefill = attrPrefills[entry.id];
                        const estimated = estimatedPickCount(prefill, leafForEntry);
                        const guessedInPrefill =
                          estimated && prefill ? Number(prefill.guessed ?? 0) : 0;
                        const pendingHint = !leafForEntry
                          ? "尚未设置 Temu 类目：点击「用于发布」选择一次，之后将按类目自动填充属性"
                          : "属性正在按类目估算（同类目仅请求一次），请稍候或刷新";
                        if (!missing.length) {
                          return (
                            <span
                              className="temu-ready-stack"
                              title={
                                estimated
                                  ? `产品属性已按类目估了 ${estimated} 项` +
                                    (guessedInPrefill
                                      ? `，其中 ${guessedInPrefill} 项是凭类目猜的（没有依据，取了第一个可用选项）`
                                      : "") +
                                    "；带入发布页后将自动填充，提交前请核对"
                                  : `成品字段齐了，不用回上游补数据。${pendingHint}`
                              }
                            >
                              <span className="temu-ready is-ok">字段齐</span>
                              {estimated ? (
                                <span className="temu-ready is-estimated">属性已估 {estimated}</span>
                              ) : (
                                <span className="temu-ready is-pending">属性待填</span>
                              )}
                            </span>
                          );
                        }
                        return (
                          <span
                            className="temu-ready is-warn"
                            title={`缺：${missing.join("、")}。另外产品属性也要在发布页填`}
                          >
                            缺 {missing.join(" / ")}
                          </span>
                        );
                      })()}
                    </td>
                    <td className="col-time" title={entry.updated_at || undefined}>
                      {/* 只到分钟：列宽有限，年份对「哪批最新」没有帮助 */}
                      {(entry.updated_at || "").replace("T", " ").slice(5, 16) || "—"}
                    </td>
                    <td className="col-actions">
                      <button
                        type="button"
                        className="temu-btn"
                        title="将该成品带入发布页，完善信息后提交"
                        onClick={() => onUseDraft(entryPrefill(entry, categoryMemo, attrPrefills, imageEdits, skuFields))}
                      >
                        编辑
                      </button>
                      <button
                        type="button"
                        className="temu-btn temu-btn-primary"
                        onClick={() => setConfirmEntry(entry)}
                      >
                        用于发布
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <p className="temu-muted temu-draft-meta is-foot">
          {query ? `匹配 ${totalCount} 条 · ` : ""}
          {/* 搜索是在库里全量筛的（不是只筛当前这几页），这点必须说清楚，
              否则用户会以为「搜不到 = 没有」 */}
          {query ? "已在全部商品里搜过" : "最近 8 个 AI 批次 / 6 个 POD 批次"}
          {productTpl ? ` · 产品模板：${productTpl}` : ""}
          {variantTpl ? ` · 变种模板：${variantTpl}` : ""}
        </p>

        {/* 每个批次每次只取一页（20 个）：批次里放了 500 个商品时，
            以前只显示前 20 个、也没有任何提示。这里明确告诉用户「加载到第几个」，
            点一下让后端把每批的偏移往后推一页。成本恒定，不会因为 500 而变慢。 */}
        {data?.has_more ? (
          <div className="temu-draft-load-more">
            <span className="temu-muted">
              每个批次已加载前 {itemOffset + 20} 个，还有更多
            </span>
            <button
              type="button"
              className="temu-btn temu-btn-sm"
              disabled={loading}
              onClick={() => setItemOffset((current) => current + 20)}
            >
              {loading ? "加载中…" : "加载更多"}
            </button>
          </div>
        ) : null}

        {totalCount > 0 && (
          <div className="temu-draft-pager">
            <span>
              第 {(currentPage - 1) * PAGE_SIZE + 1}-{Math.min(currentPage * PAGE_SIZE, totalCount)} 条，
              共 {totalCount} 条
              {hidden.length > 0 ? `（另有 ${hidden.length} 条本机隐藏）` : ""}
            </span>
            <div className="temu-draft-pager-ctrl">
              <button type="button" disabled={currentPage <= 1} onClick={() => goPage(currentPage - 1)}>
                ‹
              </button>
              <button
                type="button"
                disabled={currentPage >= totalPages}
                onClick={() => goPage(currentPage + 1)}
              >
                ›
              </button>
              <span>前往</span>
              <input
                type="number"
                min={1}
                max={totalPages}
                value={currentPage}
                onChange={(event) => {
                  const next = Number(event.target.value);
                  if (Number.isFinite(next)) goPage(Math.min(Math.max(1, next), totalPages));
                }}
              />
              <span>/ {totalPages} 页 · {PAGE_SIZE} 条/页</span>
            </div>
          </div>
        )}
      </section>


      {batchEditOpen && (
        <TemuBatchEditPage
          entries={
            batchFix?.page === "edit"
              ? entries.filter((entry) => batchFix.ids.includes(entry.id))
              : entries.filter((entry) => selected.has(entry.id))
          }
          edits={edits}
          skuFields={skuFields}
          focusFields={batchFix?.page === "edit" ? batchFix.fields : undefined}
          onSave={(next) => {
            setEdits(next);
            saveMap(scoped(DRAFT_EDITS_KEY), next);
          }}
          onSaveSkuFields={(next) => {
            setSkuFields(next);
            saveMap(scoped(DRAFT_SKU_FIELDS_KEY), next);
            setBatchEditOpen(false);
            setBatchFix(null);
          }}
          onClose={() => {
            setBatchEditOpen(false);
            setBatchFix(null);
          }}
        />
      )}

      {batchImageOpen && (
        <TemuBatchImagePage
          entries={
            batchFix?.page === "image"
              ? entries.filter((entry) => batchFix.ids.includes(entry.id))
              : entries.filter((entry) => selected.has(entry.id))
          }
          imageEdits={imageEdits}
          onSave={(next) => {
            setImageEdits(next);
            saveMap(scoped(DRAFT_IMAGES_KEY), next);
            setBatchImageOpen(false);
            setBatchFix(null);
          }}
          onClose={() => {
            setBatchImageOpen(false);
            setBatchFix(null);
          }}
        />
      )}

      {batchOpen &&
        createPortal(
          <div className="temu-edit-backdrop" onClick={() => setBatchOpen(false)}>
            <div
              className="temu-edit-dialog temu-batch-dialog"
              role="dialog"
              aria-modal="true"
              aria-label="批量发布"
              onClick={(event) => event.stopPropagation()}
            >
              <header className="temu-edit-head">
                <div>
                  <strong>批量发布</strong>
                  <span>已选 {batchTargets.length} 条，将逐条提交到店铺</span>
                </div>
                <button type="button" onClick={() => setBatchOpen(false)} aria-label="关闭">
                  ×
                </button>
              </header>

              <div className="temu-batch-body">
                <label className="temu-field">
                  <span>
                    产品模板<em className="temu-required">*</em>
                    <em className="temu-muted">类目、必填属性、运费模板、仓库都取自这里</em>
                  </span>
                  <select
                    className="temu-input"
                    value={productTpl}
                    onChange={(event) => setProductTpl(event.target.value)}
                  >
                    <option value="">
                      {productTemplates.length ? "请选择产品模板" : "还没有产品模板"}
                    </option>
                    {productTemplates.map((item) => (
                      <option key={item.name} value={item.name}>
                        {item.name}（{item.categoryPath.map((step) => step.catName).join(" > ")}）
                      </option>
                    ))}
                  </select>
                </label>

                <label className="temu-field">
                  <span>
                    变种模板<em className="temu-muted">可选：按模板的颜色/尺码铺变种</em>
                  </span>
                  <select
                    className="temu-input"
                    value={variantTpl}
                    onChange={(event) => setVariantTpl(event.target.value)}
                  >
                    <option value="">不套用变种模板</option>
                    {variantTemplates.map((item) => (
                      <option key={item.name} value={item.name}>
                        {item.name}（{item.colorsText} × {item.sizesText}）
                      </option>
                    ))}
                  </select>
                </label>

                {batchCategoryConflict && (
                  <p className="temu-confirm-warn">{batchCategoryConflict}</p>
                )}
                {batchCommonPicks && (
                  <p className="temu-confirm-warn">
                    下面的产品属性取自本批第一条成品的自动估值，<strong>整批共用</strong> ——
                    发布前请核对，尤其是标着「估」的项。
                  </p>
                )}
                <BatchManualConfig
                  onChange={setManualTemplate}
                  initialPath={batchCommonCategory}
                  initialPicks={batchCommonPicks}
                />

                {/*
                  发布前预检：能本地算出来的失败原因先摆出来。
                  以前是点了就开始逐条传图，10 条里 6 条缺图，等它跑完才知道。
                */}
                <div className="temu-batch-precheck">
                  <div className="temu-batch-precheck-head">
                    <strong>发布前预检</strong>
                    {blockedPrecheck.length ? (
                      <span className="temu-batch-precheck-bad">
                        可发 {batchTargets.length - blockedPrecheck.length} 条 · 预计失败{" "}
                        {blockedPrecheck.length} 条
                        {blockedPrecheck.some((item) => item.blocked.some((reason) => precheckFixTarget(reason))) ? (
                          <button
                            type="button"
                            className="temu-link"
                            onClick={() => openFix(blockedPrecheck)}
                            title="被拦的条目只列出来改：缺哪列高亮哪列"
                          >
                            一起去补
                          </button>
                        ) : null}
                      </span>
                    ) : (
                      <span className="temu-batch-precheck-ok">
                        可发 {batchTargets.length} 条 · 本地检查全过
                      </span>
                    )}
                    {blockedPrecheck.length ? (
                      <label className="temu-batch-precheck-skip">
                        <input
                          type="checkbox"
                          checked={skipBroken}
                          onChange={(event) => setSkipBroken(event.target.checked)}
                        />
                        跳过未通过预检的 {blockedPrecheck.length} 条
                      </label>
                    ) : null}
                  </div>
                  {blockedPrecheck.length ? (
                    <ul className="temu-batch-precheck-list">
                      {blockedPrecheck.slice(0, 5).map((item) => (
                        <li key={item.id}>
                          <span>{item.title}</span>
                          <em>{item.blocked.join("；")}</em>
                          {item.blocked.some((reason) => precheckFixTarget(reason)) ? (
                            <button
                              type="button"
                              className="temu-link"
                              onClick={() => openFix([item])}
                              title="只列这一条去改，缺的列会高亮"
                            >
                              去补
                            </button>
                          ) : null}
                        </li>
                      ))}
                      {blockedPrecheck.length > 5 ? (
                        <li className="is-more">… 还有 {blockedPrecheck.length - 5} 条同样发不出去</li>
                      ) : null}
                    </ul>
                  ) : null}
                  {warnPrecheck.length ? (
                    <p className="temu-batch-precheck-warn">
                      {warnPrecheck.length} 条有提醒（
                      {Array.from(new Set(warnPrecheck.flatMap((item) => item.warnings)))
                        .slice(0, 2)
                        .join("；")}
                      ）：能发，但结果可能不是你要的
                    </p>
                  ) : null}
                  {blockedPrecheck.length && !skipBroken ? (
                    <p className="temu-batch-precheck-warn">
                      已关掉跳过：这 {blockedPrecheck.length} 条会照样提交，大概率逐个失败并进失败列表。
                    </p>
                  ) : null}
                </div>

                <ul className="temu-batch-list">
                  {batchTargets.slice(0, 6).map((entry) => (
                    <li key={entry.id}>
                      <span>{entry.title || entry.subtitle || "（没有标题）"}</span>
                      <em>{entry.source === "ai" ? "AI" : entry.source === "direct" ? "直链" : "POD"}</em>
                    </li>
                  ))}
                  {batchTargets.length > 6 ? <li className="is-more">… 还有 {batchTargets.length - 6} 条</li> : null}
                </ul>

                {productTemplates.length === 0 && !manualTemplate ? (
                  <p className="temu-confirm-warn">
                    还没有产品模板：在上面「现场配置」里选一个类目、填完必填属性、选好运费模板和仓库，就能直接发这批。
                  </p>
                ) : (
                  <p className="temu-edit-note">
                    接口非幂等：重复提交会在店铺里多出商品；中途某条失败只跳过它，原因进「发布历史」。
                    同一条成品 24 小时内重复提交会被拦一次，需要你二次确认。
                  </p>
                )}
              </div>

              <footer className="temu-edit-foot">
                <button type="button" className="temu-btn" onClick={() => setBatchOpen(false)}>
                  取消
                </button>
                <div>
                  {productTemplates.length === 0 ? (
                    <button
                      type="button"
                      className="temu-btn"
                      onClick={() => {
                        setBatchOpen(false);
                        onCreateProduct?.();
                      }}
                    >
                      去创建模板
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="temu-btn temu-btn-primary"
                    // 现场配置（manualTemplate）也是一份合法模板：只看 productTpl 的话，
                    // 一个模板都没存过的用户按提示填完现场配置，按钮还是灰的 —— 死路。
                    disabled={(!productTpl && !manualTemplate) || batchState.running || !runnableTargets.length}
                    onClick={() => void runBatchPublish()}
                  >
                    {batchState.running
                      ? "提交中…"
                      : runnableTargets.length
                        ? `开始发布（${runnableTargets.length} 条）`
                        : "没有可发的条目"}
                  </button>
                </div>
              </footer>
            </div>
          </div>,
          document.body,
        )}

      {remarkTargets.length > 0 &&
        createPortal(
          <div className="temu-edit-backdrop" onClick={() => setRemarkTargets([])}>
            <div
              className="temu-edit-dialog temu-confirm-dialog"
              role="dialog"
              aria-modal="true"
              aria-label="批量备注"
              onClick={(event) => event.stopPropagation()}
            >
              <header className="temu-edit-head">
                <div>
                  <strong>批量备注</strong>
                  <span>
                    给选中的 {remarkTargets.length} 条加一句备注 · 只在本机显示，不会提交到 Temu
                  </span>
                </div>
                <button type="button" onClick={() => setRemarkTargets([])} aria-label="关闭">
                  ×
                </button>
              </header>
              <label className="temu-field">
                <span>备注内容</span>
                <input
                  className="temu-input"
                  autoFocus
                  value={remarkText}
                  onChange={(event) => setRemarkText(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") confirmBulkRemark();
                  }}
                  placeholder="例如：主图待补 / 价格待核 / 等供应商回复"
                />
              </label>
              <footer className="temu-edit-foot">
                <button type="button" className="temu-btn" onClick={() => setRemarkTargets([])}>
                  取消
                </button>
                <button
                  type="button"
                  className="temu-btn temu-btn-primary"
                  disabled={!remarkText.trim()}
                  onClick={confirmBulkRemark}
                >
                  保存备注
                </button>
              </footer>
            </div>
          </div>,
          document.body,
        )}

      {deleteTargets.length > 0 &&
        createPortal(
          <div className="temu-edit-backdrop" onClick={() => setDeleteTargets([])}>
            <div
              className="temu-edit-dialog temu-confirm-dialog"
              role="dialog"
              aria-modal="true"
              aria-label="批量删除"
              onClick={(event) => event.stopPropagation()}
            >
              <header className="temu-edit-head">
                <div>
                  <strong>从成品库移除</strong>
                  <span>只影响本机展示，Temu 店铺里的商品不受影响，随时可以恢复</span>
                </div>
                <button type="button" onClick={() => setDeleteTargets([])} aria-label="关闭">
                  ×
                </button>
              </header>
              <p className="temu-edit-note">
                选中的 {deleteTargets.length} 条会从成品库隐藏，右上角「已隐藏 N 条 · 恢复」可以全部还原。
              </p>
              <footer className="temu-edit-foot">
                <button type="button" className="temu-btn" onClick={() => setDeleteTargets([])}>
                  取消
                </button>
                <button type="button" className="temu-btn temu-btn-primary" onClick={confirmBulkDelete}>
                  隐藏这 {deleteTargets.length} 条
                </button>
              </footer>
            </div>
          </div>,
          document.body,
        )}

      {confirmEntry &&
        createPortal(
          <div className="temu-edit-backdrop" onClick={() => setConfirmEntry(null)}>
            <div
              className="temu-edit-dialog temu-confirm-dialog"
              role="dialog"
              aria-modal="true"
              aria-label="确认发布信息"
              onClick={(event) => event.stopPropagation()}
            >
              <header className="temu-edit-head">
                <div>
                  <strong>确认发布信息</strong>
                  <span>{sourceLabelOf(confirmEntry.source)}</span>
                </div>
                <button type="button" onClick={() => setConfirmEntry(null)} aria-label="关闭">
                  ×
                </button>
              </header>

              <div className="temu-confirm-top">
                <span className="temu-confirm-thumb">
                  <DraftThumb
                    path={confirmEntry.main_image || confirmEntry.images[0]}
                    alt={confirmEntry.title || "成品图"}
                    onPreview={(src, alt) => setPreview({ src, alt })}
                  />
                </span>
                <div className="temu-confirm-title">
                  <strong>{confirmEntry.title || confirmEntry.subtitle || "（没有标题）"}</strong>
                  <span>美国 · {siteCategoryLabel(confirmEntry, categoryMemo)}</span>
                </div>
              </div>

              <dl className="temu-confirm-grid">
                <div>
                  <dt>SKU 货号</dt>
                  <dd>{confirmEntry.sku || "—"}</dd>
                </div>
                <div>
                  <dt>申报价格</dt>
                  <dd className="is-strong">{yuanText(confirmEntry.declared_price)}</dd>
                </div>
                <div>
                  <dt>建议售价</dt>
                  <dd>{yuanText(confirmEntry.suggested_price)}</dd>
                </div>
                <div>
                  <dt>库存</dt>
                  <dd className={Number(confirmEntry.stock) > 0 ? undefined : "is-bad"}>
                    {Number(confirmEntry.stock) > 0 ? numericText(confirmEntry.stock) : "未填"}
                  </dd>
                </div>
                <div>
                  <dt>重量</dt>
                  <dd>{confirmEntry.weight_g ? `${numericText(confirmEntry.weight_g)} g` : "—"}</dd>
                </div>
                <div>
                  <dt>尺寸（cm）</dt>
                  <dd>{dimensionText(confirmEntry)}</dd>
                </div>
                <div>
                  <dt>变种</dt>
                  <dd>{specText(confirmEntry)}</dd>
                </div>
                <div>
                  <dt>图片</dt>
                  <dd className={confirmEntry.images.length ? undefined : "is-bad"}>
                    {confirmEntry.images.length ? `${confirmEntry.images.length} 张` : "没有图"}
                  </dd>
                </div>
              </dl>

              {Number(confirmEntry.stock) > 0 ? null : (
                <p className="temu-confirm-warn">
                  库存没有可用值：Temu 半托管要求 ≥1，进发布页后得先填上，否则提交会被拒。
                </p>
              )}

              <p className="temu-edit-note">
                确认后会带着这些信息进入「发布商品」页；还要选类目、核对类目属性，点那里的「提交发布」才真正上架。
              </p>
              <footer className="temu-edit-foot">
                <button type="button" className="temu-btn" onClick={() => setConfirmEntry(null)}>
                  再看看
                </button>
                <div>
                  <button
                    type="button"
                    className="temu-btn"
                    onClick={() => {
                      openEditor(confirmEntry);
                      setConfirmEntry(null);
                    }}
                  >
                    先改一下
                  </button>
                  <button type="button" className="temu-btn temu-btn-primary" onClick={confirmUseDraft}>
                    确定发布
                  </button>
                </div>
              </footer>
            </div>
          </div>,
          document.body,
        )}

      {editing &&
        createPortal(
          <div className="temu-edit-backdrop" onClick={() => setEditing(null)}>
            <div
              className="temu-edit-dialog"
              role="dialog"
              aria-modal="true"
              aria-label="编辑成品"
              onClick={(event) => event.stopPropagation()}
            >
              <header className="temu-edit-head">
                <div>
                  <strong>编辑成品</strong>
                  <span>{sourceLabelOf(editing.source)}</span>
                </div>
                <button type="button" onClick={() => setEditing(null)} aria-label="关闭">
                  ×
                </button>
              </header>
              <div className="temu-edit-body">
                {EDIT_FIELDS.map((field) => (
                  <label
                    key={field.key}
                    className={field.key === "title" ? "is-wide" : undefined}
                  >
                    <span>{field.label}</span>
                    <input
                      value={editForm[field.key] ?? ""}
                      onChange={(event) =>
                        setEditForm((current) => ({ ...current, [field.key]: event.target.value }))
                      }
                    />
                  </label>
                ))}
              </div>
              <p className="temu-edit-note">
                修改只保存在本机，不会写回产品处理；点「用于发布」时会把改动一起带进发布页。
              </p>
              <footer className="temu-edit-foot">
                <button type="button" className="temu-btn" onClick={resetEdit} disabled={!edits[editing.id]}>
                  恢复默认
                </button>
                <div>
                  <button type="button" className="temu-btn" onClick={() => setEditing(null)}>
                    取消
                  </button>
                  <button type="button" className="temu-btn temu-btn-primary" onClick={saveEdit}>
                    保存
                  </button>
                </div>
              </footer>
            </div>
          </div>,
          document.body,
        )}

      {preview &&
        createPortal(
        <div
          className="temu-image-preview"
          role="dialog"
          aria-modal="true"
          aria-label="图片预览"
          onClick={() => setPreview(null)}
        >
          <img
            src={preview.src}
            alt={preview.alt}
            referrerPolicy="no-referrer"
            onClick={(event) => event.stopPropagation()}
          />
          <button
            type="button"
            className="temu-image-preview-close"
            onClick={() => setPreview(null)}
            aria-label="关闭预览"
          >
            ×
          </button>
        </div>,
          document.body,
        )}
    </div>
  );
}
