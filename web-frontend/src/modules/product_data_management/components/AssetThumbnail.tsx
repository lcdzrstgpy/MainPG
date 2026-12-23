import { useAssetThumb } from "./AssetThumb";

/** 单张素材缩略图；读取失败显示占位，不阻塞列表。 */
export function AssetThumbnail({ assetId, alt }: { assetId: string; alt: string }) {
  const url = useAssetThumb(assetId);
  if (!url) return <div className="pdm-thumb is-empty" aria-hidden="true" />;
  return <img className="pdm-thumb" src={url} alt={alt} loading="lazy" />;
}
