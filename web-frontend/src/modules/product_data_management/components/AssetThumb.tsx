import { useEffect, useState } from "react";
import { fetchAssetBlob } from "../api/productDataApi";

/**
 * 素材缩略图 blob 缓存：
 * - 同一 assetId 只请求一次，命中缓存直接复用 objectURL；
 * - 并发请求受限（列表页一次最多几十张缩略图，避免把后端打满）；
 * - 失败不缓存，下次挂载可重试。
 */
const MAX_CONCURRENT = 4;
const MAX_CACHE = 200;

const cache = new Map<string, string>();
const inflight = new Map<string, Promise<string>>();
const queue: Array<() => void> = [];
let running = 0;

function pump(): void {
  while (running < MAX_CONCURRENT && queue.length > 0) {
    const run = queue.shift();
    if (!run) break;
    running += 1;
    run();
  }
}

function loadThumb(assetId: string): Promise<string> {
  const cached = cache.get(assetId);
  if (cached) return Promise.resolve(cached);
  const existing = inflight.get(assetId);
  if (existing) return existing;
  const task = new Promise<string>((resolve, reject) => {
    queue.push(() => {
      fetchAssetBlob(assetId)
        .then((blob) => {
          const url = URL.createObjectURL(blob);
          cache.set(assetId, url);
          if (cache.size > MAX_CACHE) {
            const oldest = cache.keys().next().value;
            if (oldest) {
              const oldUrl = cache.get(oldest);
              cache.delete(oldest);
              if (oldUrl) URL.revokeObjectURL(oldUrl);
            }
          }
          resolve(url);
        })
        .catch((error) => reject(error))
        .finally(() => {
          running -= 1;
          inflight.delete(assetId);
          pump();
        });
    });
    pump();
  });
  inflight.set(assetId, task);
  return task;
}

/** 素材缩略图：带缓存/并发限制，避免列表里几十张图同时打后端。 */
export function useAssetThumb(assetId: string, enabled = true): string {
  const [url, setUrl] = useState(() => (assetId ? cache.get(assetId) ?? "" : ""));
  useEffect(() => {
    if (!assetId || !enabled) {
      setUrl(assetId ? cache.get(assetId) ?? "" : "");
      return undefined;
    }
    const cached = cache.get(assetId);
    if (cached) {
      setUrl(cached);
      return undefined;
    }
    let disposed = false;
    setUrl("");
    loadThumb(assetId)
      .then((next) => {
        if (!disposed) setUrl(next);
      })
      .catch(() => {
        if (!disposed) setUrl("");
      });
    return () => {
      disposed = true;
    };
  }, [assetId, enabled]);
  return url;
}
