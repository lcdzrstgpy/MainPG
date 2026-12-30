import type { DraftVariant, StoredSkuAvailability } from '../types';
import { normalizeCdnImageUrl } from '../utils/cdnImage.ts';

export type VariantImageMode = 'source' | 'main' | 'auto' | 'ai';

export function keepFeaturedAutoSource(featured: boolean | undefined, mode: VariantImageMode): boolean {
  return featured === true && mode === 'auto';
}

/** 预检规格图取值；精选自动缺图用空串表示，不再拿主图顶替。 */
export function resolveSkuExportImage(
  mode: VariantImageMode,
  entry: { overrideUrl: string; sourceImage: string },
  mainImageUrl: string,
  availability: StoredSkuAvailability | null,
  featured?: boolean,
): { url: string; kind: 'manual' | 'main' | 'source' } {
  if (entry.overrideUrl) return { url: entry.overrideUrl, kind: 'manual' };
  if (keepFeaturedAutoSource(featured, mode)) return { url: entry.sourceImage, kind: 'source' };
  if (mode === 'main' || mode === 'ai' || (mode === 'auto' && !(availability?.usable_source && entry.sourceImage))) {
    if (mainImageUrl) return { url: mainImageUrl, kind: 'main' };
  }
  return { url: entry.sourceImage, kind: 'source' };
}

export type VariantAttributePresentation = {
  name: string;
  value: string;
};

export type VariantPresentation = {
  label: string;
  imageUrl: string;
  priceLabel: string;
  attributes: VariantAttributePresentation[];
};

function safeImageUrl(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
      ? normalizeCdnImageUrl(parsed.href)
      : '';
  } catch {
    return '';
  }
}

function priceLabel(variant: DraftVariant, fallbackCurrency = ''): string {
  const sourcePrice = typeof variant.source_price === 'number' ? variant.source_price : Number.NaN;
  const cnyPrice = typeof variant.price_cny === 'number' ? variant.price_cny : Number.NaN;
  const hasSourcePrice = Number.isFinite(sourcePrice);
  const amount = hasSourcePrice ? sourcePrice : cnyPrice;
  if (!Number.isFinite(amount)) return '-';
  const currency = hasSourcePrice
    ? String(variant.source_currency || fallbackCurrency || '').toUpperCase()
    : String(fallbackCurrency || 'CNY').toUpperCase();
  const symbols: Record<string, string> = { CNY: '¥', USD: '$', CAD: 'CA$', EUR: '€', GBP: '£', AUD: 'A$' };
  return `${symbols[currency] || `${currency || 'CNY'} `}${amount}`;
}

export function variantPresentation(
  variant: DraftVariant,
  fallbackCurrency = '',
  fallbackImageUrl = '',
): VariantPresentation {
  const attributes = Object.entries(variant.attributes || {})
    .map(([name, value]) => ({ name: String(name).trim(), value: String(value ?? '').trim() }))
    .filter((attribute) => attribute.name && attribute.value);

  return {
    label: attributes.map((attribute) => attribute.value).join('/'),
    imageUrl: safeImageUrl(variant.image_url ?? variant.imageUrl) || safeImageUrl(fallbackImageUrl),
    priceLabel: priceLabel(variant, fallbackCurrency),
    attributes,
  };
}
