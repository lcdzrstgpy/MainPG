import { httpJson } from "../../transport/http/client";

const WEIGHT_FILTER_PATH = "/desktop/basic-settings/weight-filter";

export type WeightFilterResponse = {
  ok: boolean;
  enabled: boolean;
  max_grams: number | null;
  updated_at?: string;
  message?: string;
};

export async function fetchWeightFilter(): Promise<WeightFilterResponse> {
  return httpJson<WeightFilterResponse>(WEIGHT_FILTER_PATH);
}

export async function saveWeightFilter(input: {
  enabled: boolean;
  max_grams: number | null;
}): Promise<WeightFilterResponse> {
  return httpJson<WeightFilterResponse>(WEIGHT_FILTER_PATH, {
    method: "PUT",
    body: input,
  });
}

/** 克 → 展示文本：≥1000 显示 kg 并去尾零，否则显示 g。 */
export function formatWeightGrams(grams: number): string {
  if (!Number.isFinite(grams) || grams <= 0) return "";
  if (grams >= 1000) {
    const text = Number((grams / 1000).toFixed(3)).toString();
    return `${text}kg`;
  }
  const text = Number(grams.toFixed(1)).toString();
  return `${text}g`;
}
