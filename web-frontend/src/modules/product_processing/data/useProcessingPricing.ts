import { useEffect, useState } from "react";
import { httpJson } from "../../../transport/http/client";

/**
 * AI 处理的实时单价与实际扣费：
 * - 单价来自 `/api/customer/billing/summary` 的 `pricing`（服务端权威值）；
 * - 实际扣费来自 `/api/customer/billing/usage` 已结算流水的 `charged_points`。
 *
 * 与 POD 的 usePodModulePricing 一样做模块级缓存，5 分钟后过期；
 * 拉取失败静默返回 null，由调用方回退到既有文案，不阻塞页面。
 */

export type ProcessingPricing = {
  /** 普通 AI 处理单条链接的实际扣费区间（积分）。 */
  productLinkMin: number;
  productLinkMax: number;
  /** 提交前冻结的保守预扣上限（积分）。 */
  reserveMax: number;
  /** 精选处理单条一口价；服务端 pricing 未下发该字段时为 null。 */
  marketingPoints: number | null;
};

type RawSummary = {
  pricing?: {
    product_link?: {
      actual_charge_min_points?: number;
      actual_charge_max_points?: number;
      reserve_max_points?: number;
    };
    features?: Record<string, { reserve_points?: number; charge_points?: number }>;
  };
};

const CACHE_TTL_MS = 5 * 60 * 1000;
const MARKETING_FEATURE_KEY = "marketing_images";

let cache: { at: number; pricing: ProcessingPricing | null } | null = null;
let inflight: Promise<ProcessingPricing | null> | null = null;

function parsePricing(summary: RawSummary): ProcessingPricing | null {
  const productLink = summary?.pricing?.product_link;
  const min = Number(productLink?.actual_charge_min_points);
  const max = Number(productLink?.actual_charge_max_points);
  if (!Number.isFinite(min) || !Number.isFinite(max)) return null;
  const reserve = Number(productLink?.reserve_max_points);
  const marketingCharge = Number(
    summary?.pricing?.features?.[MARKETING_FEATURE_KEY]?.charge_points,
  );
  return {
    productLinkMin: min,
    productLinkMax: max,
    reserveMax: Number.isFinite(reserve) ? reserve : max,
    marketingPoints: Number.isFinite(marketingCharge) ? marketingCharge : null,
  };
}

export async function loadProcessingPricing(): Promise<ProcessingPricing | null> {
  if (cache && Date.now() - cache.at < CACHE_TTL_MS) return cache.pricing;
  if (inflight) return inflight;
  inflight = httpJson<RawSummary>("/api/customer/billing/summary")
    .then((summary) => {
      const pricing = parsePricing(summary);
      cache = { at: Date.now(), pricing };
      return pricing;
    })
    .catch(() => null)
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

export function useProcessingPricing(): ProcessingPricing | null {
  const [pricing, setPricing] = useState<ProcessingPricing | null>(null);

  useEffect(() => {
    let alive = true;
    void loadProcessingPricing().then((value) => {
      if (alive) setPricing(value);
    });
    return () => {
      alive = false;
    };
  }, []);

  return pricing;
}

/** 积分展示：整数不带小数，非整数最多保留 2 位（如 12.5）。 */
export function formatPoints(value: number): string {
  if (!Number.isFinite(value)) return "0";
  const rounded = Math.round(value * 100) / 100;
  return Number.isInteger(rounded) ? String(rounded) : String(rounded);
}

type RawUsageEntry = {
  task?: string | number;
  charged_points?: number;
};

/** 读取某个处理任务在服务端已结算流水中实际扣除的积分合计；查不到返回 null。 */
export function useTaskActualPoints(
  taskId: number | null | undefined,
  enabled: boolean,
): number | null {
  const [points, setPoints] = useState<number | null>(null);

  useEffect(() => {
    if (!enabled || taskId == null) {
      setPoints(null);
      return;
    }
    let alive = true;
    void httpJson<{ items?: RawUsageEntry[] }>("/api/customer/billing/usage?limit=100")
      .then((data) => {
        if (!alive) return;
        const items = Array.isArray(data?.items) ? data.items : [];
        const matched = items.filter(
          (item) => String(item?.task ?? "") === String(taskId),
        );
        if (!matched.length) {
          setPoints(null);
          return;
        }
        const total = matched.reduce(
          (sum, item) => sum + Number(item?.charged_points || 0),
          0,
        );
        setPoints(Number.isFinite(total) ? total : null);
      })
      .catch(() => {
        if (alive) setPoints(null);
      });
    return () => {
      alive = false;
    };
  }, [enabled, taskId]);

  return points;
}
