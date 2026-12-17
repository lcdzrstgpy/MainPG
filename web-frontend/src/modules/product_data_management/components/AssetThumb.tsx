import { useEffect, useState } from "react";
import { fetchAssetBlob } from "../api/productDataApi";

/** 素材缩略图：素材本体要带令牌读，统一走 blob 缓存，避免列表里塞满 <img> 401。 */
export function useAssetThumb(assetId: string): string {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let disposed = false;
    let objectUrl = "";
    if (!assetId) {
      setUrl("");
      return undefined;
    }
    fetchAssetBlob(assetId)
      .then((blob) => {
        if (disposed) return;
        objectUrl = URL.createObjectURL(blob);
        setUrl(objectUrl);
      })
      .catch(() => {
        if (!disposed) setUrl("");
      });
    return () => {
      disposed = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [assetId]);
  return url;
}
