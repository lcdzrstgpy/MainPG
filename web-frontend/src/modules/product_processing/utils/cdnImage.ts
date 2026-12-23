// CDN 图片地址归一化：把 Temu / 1688 等页面带回来的实时缩图管道提升为原图规格。
//
// 采集插件抓到的图片地址常带 `?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E`
// 这类 CDN 缩图管道（实测只返回 50x50），前端若直接渲染就是糊图；原图（去掉该查询串）
// 才是清晰的。这里做一次兜底归一化，历史草稿与新数据都能受益。
//
// 与后端 wh_local/shared/cdn_image_url.py 口径保持一致：
// - 纯 `imageMogr2/...` 管道：丢弃整段查询串取原图；
// - 纯 `imageView2/...` 管道：仅 kwcdn 改写为 `imageView2/2/w/1200/q/90`；
// - 带 `&`/`=` 的查询串（如 OSS 签名）保持原样，避免破坏鉴权。

function isCdnThumbnailQuery(query: string): boolean {
  const text = String(query || '').trim();
  if (!text || text.includes('&') || text.includes('=')) return false;
  const lowered = text.toLowerCase();
  return lowered.startsWith('imagemogr2/') || lowered.startsWith('imageview2/');
}

export function normalizeCdnImageUrl(value: unknown): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  let parsed: URL;
  try {
    parsed = new URL(raw, typeof window !== 'undefined' ? window.location.origin : 'http://localhost');
  } catch {
    return raw;
  }
  const query = parsed.search.replace(/^\?/, '');
  if (!isCdnThumbnailQuery(query)) return raw;
  if (query.toLowerCase().startsWith('imageview2/')) {
    if (!parsed.hostname.toLowerCase().endsWith('kwcdn.com')) return raw;
    parsed.search = '?imageView2/2/w/1200/q/90';
    return parsed.href;
  }
  parsed.search = '';
  return parsed.href;
}
