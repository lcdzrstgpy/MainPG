import { useEffect, useRef, useState } from "react";
import { useAssetThumb } from "./AssetThumb";

/** 单张素材缩略图；读取失败或尚未进入视口显示占位，不阻塞列表。 */
export function AssetThumbnail({
  assetId,
  alt,
  enabled = true,
}: {
  assetId: string;
  alt: string;
  enabled?: boolean;
}) {
  const nodeRef = useRef<HTMLDivElement | null>(null);
  const [inView, setInView] = useState(false);

  useEffect(() => {
    if (!enabled || inView) return undefined;
    const node = nodeRef.current;
    if (!node || typeof IntersectionObserver === "undefined") {
      setInView(true);
      return undefined;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin: "300px" },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [enabled, inView]);

  const url = useAssetThumb(assetId, enabled && inView);
  if (!url) return <div ref={nodeRef} className="pdm-thumb is-empty" aria-hidden="true" />;
  return <img className="pdm-thumb" src={url} alt={alt} loading="lazy" />;
}
