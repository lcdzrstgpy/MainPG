import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import ts from "typescript";
import { renderToStaticMarkup } from "react-dom/server";

const require = createRequire(import.meta.url);

// 编译并执行真实 TSX；仅替换边界依赖和 hooks，离线检查实际渲染与点击逻辑。
function loadComponent(path: string, overrides: Record<string, unknown> = {}) {
  const source = readFileSync(new URL(path, import.meta.url), "utf8");
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const exports: Record<string, any> = {};
  const dependencies = {
    productProcessingApiContext: () => ({ workspaceId: "offline", baseUrl: "", token: "" }),
    loadComboHistory: () => [],
    backgroundById: () => null,
    ImageComboPicker: () => null,
    DEFAULT_PANEL_SELECTIONS: [],
    SIMPLE_PRESETS: [],
    SYSTEM_BACKGROUNDS: [],
    useProcessingPricing: () => null,
    useTaskActualPoints: () => null,
    formatPoints: (value: number) => String(value),
    ...overrides,
  };
  const localRequire = (name: string) => {
    if (Object.hasOwn(overrides, name)) return overrides[name];
    if (name === "react" || name === "react/jsx-runtime" || name === "react-dom") return require(name);
    if (name.endsWith("precheckImageModel")) return {
      assetThumbUrl: (asset: any) => asset.preview_url,
      assetFullUrl: (asset: any) => asset.preview_url,
    };
    return dependencies;
  };
  new Function("require", "exports", code)(localRequire, exports);
  return exports;
}

function hooks(overrides: Record<number, unknown> = {}) {
  let cursor = 0;
  const values: unknown[] = [];
  return {
    values,
    reset: () => { cursor = 0; },
    react: {
      useState(initial: any) {
        const index = cursor++;
        if (!(index in values)) values[index] = Object.hasOwn(overrides, index)
          ? overrides[index] : typeof initial === "function" ? initial() : initial;
        return [values[index], (next: any) => { values[index] = typeof next === "function" ? next(values[index]) : next; }];
      },
      useRef: (current: unknown) => ({ current }),
      useMemo: (factory: () => unknown) => factory(),
      useEffect: () => {},
    },
  };
}

function nodes(tree: any): any[] {
  if (tree == null || typeof tree === "boolean") return [];
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  if (typeof tree !== "object") return [tree];
  return [tree, ...nodes(tree.props?.children)];
}

function text(tree: any): string {
  return nodes(tree).filter((node) => typeof node === "string" || typeof node === "number").join("");
}

function button(tree: any, label: string): any {
  return nodes(tree).find((node) => node.type === "button" && text(node) === label);
}

function batch(status = "completed", result: Record<string, unknown> = {}, success = 0) {
  return {
    task_id: 7, task: { status }, success_count: success, total_count: 1,
    processed_count: 1, failed_count: 0, skipped_count: 0, outputs: {},
    items: [{ id: 1, item_id: 1, product_draft_id: 8, skc: "offline", title: "测试商品", status: "attention_required", reason: "", result }],
  };
}

function taskPage(data: any) {
  const state = hooks({ 2: data, 10: true });
  const opened: number[] = [];
  const { ProductProcessingTaskPage } = loadComponent("./ProductProcessingTaskPage.tsx", { react: state.react });
  return { tree: ProductProcessingTaskPage({ onOpenPrecheck: (id: number) => opened.push(id) }), opened };
}

test("素材库实际渲染独立精选合成图分组与卡片", () => {
  const { PrecheckMaterialLibrary } = loadComponent("../components/PrecheckMaterialLibrary.tsx");
  const html = renderToStaticMarkup(PrecheckMaterialLibrary({
    assets: [{ id: "composite-1", origin: "composite", bucket: "processed", preview_url: "/offline.jpg" }],
    manifest: { main_asset_id: "", carousel_asset_ids: [], detail_asset_ids: [] }, disabled: false,
  }));
  assert.match(html, /<strong>精选合成图<\/strong>/);
  assert.match(html, /1 项/);
  assert.match(html, /src="\/offline.jpg"/);
  assert.match(html, /加入轮播/);
});

test('发布失败卡片显示共用图的全部商品并可一键剔除', () => {
  const { PrecheckFinalizeProgress } = loadComponent('../components/PrecheckFinalizeProgress.tsx', {
    '../data/precheckImageModel': { assetThumbUrl: (asset: any) => asset?.preview_url ?? '' },
  });
  let excluded = 0;
  const tree = PrecheckFinalizeProgress({
    run: { id: 'failed-run', status: 'publish_failed', total_count: 1, published_count: 0, failed_count: 1,
      errors: [{ content_hash: 'same', code: 'preview_publish_failed', message: '上传失败', affected_assets: [
        { asset_id: 'a', product_draft_id: 11 }, { asset_id: 'b', product_draft_id: 22 },
      ] }] },
    assets: [{ id: 'a', preview_url: '/a.jpg' }, { id: 'b', preview_url: '/b.jpg' }], retrying: false,
    onExcludeFailed: () => { excluded += 1; },
  });
  const html = renderToStaticMarkup(tree);
  assert.match(html, /商品 #11/);
  assert.match(html, /商品 #22/);
  assert.match(html, /src="\/a.jpg"/);
  assert.match(html, /src="\/b.jpg"/);
  button(tree, '一键剔除失败商品（2 个）').props.onClick();
  assert.equal(excluded, 1);
  const generic = renderToStaticMarkup(PrecheckFinalizeProgress({
    run: { id: 'generic', status: 'publish_failed', total_count: 0, published_count: 0, failed_count: 1,
      errors: [{ code: 'timeout', message: '导出超时' }] }, assets: [], retrying: false,
  }));
  assert.match(generic, /导出任务/);
  assert.doesNotMatch(generic, /商品 #undefined/);
});

test("零成功终态有结果图可查看，partial 标记或原图本身不算产图", () => {
  for (const status of ["completed", "completed_with_review", "partial_failure", "failed"]) {
    for (const key of ["carousel_image_paths", "detail_image_paths", "provider_original_image_paths"]) {
      const { tree, opened } = taskPage(batch(status, { [key]: ["/offline.jpg"], partial_result: true }));
      const entry = button(tree, "查看已有结果");
      assert.equal(entry.props.disabled, false, `${status}/${key}`);
      entry.props.onClick();
      assert.deepEqual(opened, [7]);
    }
  }
  for (const result of [
    {}, { partial_result: true }, { image_url: "/source.jpg" },
    { carousel_image_paths: ["", "  "] }, { detail_image_paths: [null, false, 123, {}, ["/nested.jpg"]] },
    { provider_original_image_paths: "/not-an-array.jpg" },
    { media_integrity: { marketing: { requested: ["a"], completed: ["a"] } } },
  ]) {
    assert.equal(button(taskPage(batch("completed", result)).tree, "查看已有结果").props.disabled, true);
  }
});

test("真实 light 结果形状以严格布尔标记开放零成功终态入口并展示营销摘要", () => {
  const result = {
    has_result_images: true,
    media_integrity: { marketing: {
      requested: ["infographic_hero", "headline_hero"], completed: ["infographic_hero"], warnings: ["材质近景已降级"],
    } },
  };
  for (const status of ["completed", "completed_with_review", "partial_failure", "failed"]) {
    const response = batch(status, result);
    assert.equal(response.success_count, 0);
    assert.ok(!Object.hasOwn(response.items[0].result, "carousel_image_paths"));
    const { tree, opened } = taskPage(response);
    const entry = button(tree, "查看已有结果");
    assert.equal(entry.props.disabled, false, status);
    entry.props.onClick();
    assert.deepEqual(opened, [7]);
    assert.ok(text(tree).includes("精选版式 1/2；缺少模板：headline_hero"));
    assert.ok(text(tree).includes("材质近景已降级"));
  }
  for (const marker of [false, undefined, null, "true", 1, [], {}]) {
    const { tree } = taskPage(batch("failed", { has_result_images: marker, partial_result: true }));
    assert.equal(button(tree, "查看已有结果").props.disabled, true, String(marker));
  }
  const compatible = taskPage(batch("failed", { has_result_images: false, detail_image_paths: ["/full.jpg"] }));
  assert.equal(button(compatible.tree, "查看已有结果").props.disabled, false);
  const page = readFileSync(new URL("./ProductProcessingTaskPage.tsx", import.meta.url), "utf8");
  assert.ok(!/\/outputs[`'\"]/.test(page), "任务页不得追加完整 outputs 请求");
});

test("light 标记不会开放处理中、暂停或零成功取消态入口", () => {
  const result = { has_result_images: true };
  for (const status of ["queued", "running"]) {
    assert.equal(button(taskPage(batch(status, result)).tree, "查看已有结果").props.disabled, true);
  }
  assert.equal(button(taskPage(batch("paused", result)).tree, "预检并导出成功商品（0）").props.disabled, true);
  assert.equal(button(taskPage(batch("cancelled", result)).tree, "预检并导出成功商品").props.disabled, true);
  assert.equal(button(taskPage(batch("cancelled", result, 1)).tree, "预检并导出成功商品").props.disabled, false);
  const runningRetry = { ...batch("completed", result), auto_repull: { status: "running", total: 1 } };
  assert.equal(button(taskPage(runningRetry).tree, "查看已有结果").props.disabled, true);
});

test("处理中、暂停和取消态不会因 partial 图片越过成功项规则", () => {
  const result = { carousel_image_paths: ["/offline.jpg"] };
  for (const status of ["queued", "running"]) {
    assert.equal(button(taskPage(batch(status, result)).tree, "查看已有结果").props.disabled, true);
  }
  assert.equal(button(taskPage(batch("paused", result)).tree, "预检并导出成功商品（0）").props.disabled, true);
  assert.equal(button(taskPage(batch("cancelled", result)).tree, "预检并导出成功商品").props.disabled, true);
  assert.equal(button(taskPage(batch("cancelled", result, 1)).tree, "预检并导出成功商品").props.disabled, false);
  const runningRetry = { ...batch("completed", result), auto_repull: { status: "running", total: 1 } };
  assert.equal(button(taskPage(runningRetry).tree, "查看已有结果").props.disabled, true);
});

test("精选部分版式失败在任务详情显示部分失败，不显示任务失败或原始状态码", () => {
  const partialResult = {
    media_integrity: { ok: false, marketing: { requested: ["a", "b", "c", "headline_hero"], completed: ["a", "b", "c"], auto_detail: true, auto_person: true } },
  };
  // 新任务：后端收尾已是 partial_failure
  const fixed = taskPage(batch("partial_failure", partialResult));
  assert.ok(text(fixed.tree).includes("部分失败"));
  assert.ok(!text(fixed.tree).includes("任务失败"));
  assert.ok(!text(fixed.tree).includes("partial_failure"));
  // 旧任务：修复前被落成 failed，但条目有部分版式产出，详情页同样按部分失败展示
  const legacy = taskPage(batch("failed", partialResult));
  assert.ok(text(legacy.tree).includes("部分失败"));
  assert.ok(!text(legacy.tree).includes("任务失败"));
  // 全部版式失败仍显示任务失败
  const allFailed = taskPage(batch("failed", {
    media_integrity: { ok: false, marketing: { requested: ["a", "b"], completed: [] } },
  }));
  assert.ok(text(allFailed.tree).includes("任务失败"));
  assert.ok(!text(allFailed.tree).includes("部分失败"));
});

test("结果行如实显示待确认、技术/配置/素材类型以及 3/4 缺失模板", () => {
  for (const [failureClass, label] of [["technical_retryable", "技术问题，可重试"], ["configuration_blocked", "配置阻断"], ["material_blocked", "素材不足"]]) {
    const { tree } = taskPage(batch("completed", {
      failure_class: failureClass,
      media_integrity: { marketing: { requested: ["a", "b", "c", "headline_hero"], completed: ["a", "b", "c"] } },
    }));
    assert.ok(text(tree).includes("待补齐/待确认"));
    assert.ok(text(tree).includes(label));
    assert.ok(text(tree).includes("精选版式 3/4；缺少模板：headline_hero"));
    assert.ok(!text(tree).includes("已过滤"));
  }
  const failed = batch();
  failed.items[0].status = "failed";
  assert.ok(nodes(taskPage(failed).tree).some((node) => node.type === "td" && text(node) === "失败"));
});

test("单条与批量重试均明确重做范围和付费，取消确认不会发请求", async () => {
  const { tree } = taskPage(batch("completed", { carousel_image_paths: ["/offline.jpg"] }));
  const previous = (globalThis as any).window;
  const prompts: string[] = [];
  (globalThis as any).window = { confirm: (message: string) => { prompts.push(message); return false; } };
  try {
    for (const label of ["重新处理", "重试全部失败（1）"]) {
      const retry = button(tree, label);
      assert.match(retry.props.title, /可能重做已有版式.*并非只补缺图.*35-45.*无论最终成功或失败/);
      await retry.props.onClick();
    }
    assert.equal(prompts.length, 2);
    for (const prompt of prompts) assert.match(prompt, /可能重做已有版式.*并非只补缺图.*35-45.*无论最终成功或失败/);
  } finally {
    (globalThis as any).window = previous;
  }
});

test("精选任务重试确认按 40 积分/条计费，不沿用普通处理 35-45 文案", async () => {
  const marketing = batch("completed", { carousel_image_paths: ["/offline.jpg"] });
  (marketing.task as any).metadata = { settings: { marketing_images: true } };
  const { tree } = taskPage(marketing);
  const previous = (globalThis as any).window;
  const prompts: string[] = [];
  (globalThis as any).window = { confirm: (message: string) => { prompts.push(message); return false; } };
  try {
    const retry = button(tree, "重新处理");
    assert.match(retry.props.title, /精选处理按 40 积分\/条计费.*无论最终成功或失败均按全额扣费/);
    assert.ok(!retry.props.title.includes("35-45"));
    await retry.props.onClick();
    assert.equal(prompts.length, 1);
    assert.match(prompts[0], /精选处理按 40 积分\/条计费/);
    assert.ok(!prompts[0].includes("35-45"));
  } finally {
    (globalThis as any).window = previous;
  }
});

test("历史页通过已有 outputs 判图，无图及取消零成功不开放入口", async () => {
  const tasks = [
    { task_id: 1, status: "completed", success_count: 0 },
    { task_id: 2, status: "failed", success_count: 0 },
    { task_id: 3, status: "cancelled", success_count: 0 },
    { task_id: 4, status: "running", success_count: 0 },
    { task_id: 5, status: "cancelled", success_count: 1 },
    { task_id: 6, status: "partial_failure", success_count: 0 },
    { task_id: 7, status: "completed", success_count: 0 },
  ].map((task) => ({ ...task, downloadable: {}, created_at: "", title: "", total_count: 1 }));
  const state = hooks();
  const calls: string[] = [];
  const opened: number[] = [];
  const { ProductProcessingHistoryPage } = loadComponent("./ProductProcessingHistoryPage.tsx", {
    react: state.react,
    ppRequest: async (_ctx: unknown, path: string) => {
      calls.push(path);
      if (path.includes("/history?")) return { tasks, total: tasks.length };
      if (path.includes("/7/")) throw new Error("offline unavailable");
      const data = batch("completed", path.includes("/1/") || path.includes("/6/") ? { detail_image_paths: ["/offline.jpg"] } : {});
      if (path.includes("/6/")) data.auto_repull = { status: "running" };
      return data;
    },
  });
  const props = { onOpenTask: () => {}, onOpenPrecheck: (id: number) => opened.push(id) };
  button(ProductProcessingHistoryPage(props), "刷新").props.onClick();
  await new Promise((resolve) => setImmediate(resolve));
  state.reset();
  const tree = ProductProcessingHistoryPage(props);
  assert.deepEqual(calls.filter((path) => path.endsWith("/outputs")).sort(), [1, 2, 6, 7].map((id) => `/api/product-processing/tasks/${id}/outputs`));
  const rows = nodes(tree).filter((node) => node.type === "li");
  assert.equal(rows.length, 7);
  button(rows[0], "查看已有结果").props.onClick();
  assert.deepEqual(opened, [1]);
  for (const index of [1, 2, 3, 5, 6]) assert.equal(button(rows[index], "查看已有结果"), undefined);
  assert.ok(button(rows[4], "进入预检"));
});
