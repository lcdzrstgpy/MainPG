// SKU 规格图 AI 重绘口径：与后端 domain/sku_redraw.py 保持一致，供 SKU 侧栏与导出确认共用。
import type { PreviewItem, StoredSkuAvailability } from '../types';
import { variantKey, variantLabel } from './skuFilter.ts';
import { keepFeaturedAutoSource, type VariantImageMode } from '../data/skuPresentation.ts';

/**
 * 单条链接的 AI 重绘张数不再设硬上限（2026-12-23 用户口径：超过 4 张的部分也要重绘，
 * 按 4 个一组无限分组）。保留常量仅为兼容旧引用，实际已不再限制。
 */
export const MAX_REDRAW_VARIANTS_PER_LINK = Number.POSITIVE_INFINITY;

/** 每 4 张重绘 SKU 图拼一组四宫格；单张或不足 4 张也按 1 组算。 */
export const REDRAW_GROUP_SIZE = 4;

/** 每重做 4 张 SKU 图（一组）额外计费 2 积分。 */
export const REDRAW_CREDITS_PER_GROUP = 2;

export type RedrawPlan = {
  /** 需要重绘的变种导出键（同图多变种都算，导出后按原图复用同一成品）。 */
  keys: Set<string>;
  /** 实际要生成的 SKU 图张数（同图只算 1 张，不设上限）。 */
  images: number;
};

export type RedrawSummary = RedrawPlan & {
  /** 本批次组数（向上取整）。 */
  groups: number;
  /** 本批次额外计费积分 = 组数 × 2。 */
  credits: number;
};

/** 该变种的原图是否属于「检测不通过、需要 AI 重绘」的一类。 */
export function isRedrawTarget(key: string, availability: StoredSkuAvailability | null): boolean {
  if (!availability) return false;
  if (availability.all_sku_chinese) return true;
  return (availability.text_box_variant_keys || []).includes(key)
    || (availability.needs_normalize_variant_keys || []).includes(key)
    || (availability.uncropable_variant_keys || []).includes(key)
    || (availability.chinese_variant_keys || []).includes(key);
}

/**
 * 单条链接的重绘计划：跳过已换图 / 已删除 / 当前策略为「全部用主图」的变种，
 * 同一张原图只算 1 张（不设张数上限，超过 4 张的部分也按 4 个一组继续分组重绘）。
 *
 * 来源链接本身没有 SKU 图时（所有变种都没有原图），按「用原 SKU 图重绘」退一步用商品
 * 主图（``fallbackImage``）当参考图：整条链接只算 1 张，出图后复用给全部变种。
 *
 * ``redrawAll`` 为真（``variant_image_mode === 'ai'``）：全部非人工换图 / 未剔除的变种都
 * 需要 AI 重绘，不依赖可用性判定结论；缺 SKU 原图的变种退到商品主图当参考图。
 */
export function planRedraw(
  variants: Array<{ key: string; overrideValue?: string; excluded?: boolean; sourceImage?: string }>,
  availability: StoredSkuAvailability | null,
  enabled: boolean,
  fallbackImage = '',
  redrawAll = false,
): RedrawPlan {
  const keys = new Set<string>();
  const images = new Set<string>();
  if (!enabled) return { keys, images: 0 };
  const fallback = String(fallbackImage || '').trim();
  const missingSkuImages = variants.length > 0
    && variants.every((entry) => !String(entry.sourceImage || '').trim());
  const useFallback = missingSkuImages && Boolean(fallback);
  if (!redrawAll && !useFallback && !availability) return { keys, images: 0 };
  for (const entry of variants) {
    if (entry.overrideValue || entry.excluded) continue;
    if (!redrawAll && !useFallback && !isRedrawTarget(entry.key, availability)) continue;
    const image = entry.sourceImage
      || (redrawAll ? fallback : (useFallback ? fallback : ''))
      || entry.key;
    if (!images.has(image)) {
      images.add(image);
    }
    keys.add(entry.key);
  }
  return { keys, images: images.size };
}

/** 合并多条链接的重绘计划，换算成组数与额外积分。 */
export function summarizeRedraw(plans: RedrawPlan[]): RedrawSummary {
  const keys = new Set<string>();
  let images = 0;
  for (const plan of plans) {
    images += plan.images;
    plan.keys.forEach((key) => keys.add(key));
  }
  const groups = Math.ceil(images / REDRAW_GROUP_SIZE);
  return { keys, images, groups, credits: groups * REDRAW_CREDITS_PER_GROUP };
}

/** 按预检项统计本批次重绘规模（导出前提醒用）。 */
export function summarizeItems(
  items: PreviewItem[],
  modeOf: (item: PreviewItem) => VariantImageMode,
  overridesOf: (item: PreviewItem) => Record<string, string>,
  excludedOf: (item: PreviewItem) => string[],
): RedrawSummary {
  const plans = items.flatMap((item) => {
    const mode = modeOf(item);
    if (mode === 'main' || keepFeaturedAutoSource(item.featured_sku, mode)) return [];
    const overrides = overridesOf(item);
    const excluded = new Set(excludedOf(item));
    const variants = (Array.isArray(item.source_variant_records) ? item.source_variant_records : [])
      .map((variant, index) => {
        const label = variantLabel(variant) || variant.display_name || `SKU ${index + 1}`;
        const key = variantKey(variant, label) || `index-${index}`;
        return {
          key,
          overrideValue: String(overrides[key] ?? '').trim(),
          excluded: excluded.has(key),
          sourceImage: String(variant.image_url ?? variant.imageUrl ?? '').trim(),
        };
      });
    return [planRedraw(
      variants,
      item.sku_availability ?? null,
      true,
      String(item.main_image ?? '').trim(),
      mode === 'ai',
    )];
  });
  return summarizeRedraw(plans);
}
