import { httpJson } from "../../transport/http/client";

const SENSITIVE_WORDS_PATH = "/desktop/basic-settings/sensitive-words";

export type SensitiveWordsResponse = {
  ok: boolean;
  words: string[];
  updated_at?: string;
  message?: string;
};

export async function fetchSensitiveWords(): Promise<SensitiveWordsResponse> {
  return httpJson<SensitiveWordsResponse>(SENSITIVE_WORDS_PATH);
}

export async function saveSensitiveWords(words: string[]): Promise<SensitiveWordsResponse> {
  return httpJson<SensitiveWordsResponse>(SENSITIVE_WORDS_PATH, {
    method: "PUT",
    body: { words },
  });
}

/** 支持换行 / 逗号 / 顿号 / 分号分隔，去空并忽略大小写去重。 */
export function parseSensitiveWordsInput(input: string): string[] {
  const tokens = input
    .split(/[\n\r,，、;；]+/)
    .map((item) => item.replace(/\s+/g, " ").trim())
    .filter(Boolean);
  const seen = new Set<string>();
  const words: string[] = [];
  for (const token of tokens) {
    const key = token.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    words.push(token);
  }
  return words;
}
