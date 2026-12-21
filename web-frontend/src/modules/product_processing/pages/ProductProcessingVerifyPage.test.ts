import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createRequire } from "node:module";
import ts from "typescript";

const require = createRequire(import.meta.url);

const page = readFileSync(new URL("./ProductProcessingVerifyPage.tsx", import.meta.url), "utf8");
const pageCss = readFileSync(new URL("../styles/ProductProcessingVerifyPage.css", import.meta.url), "utf8");

test("draft toolbar sticks via CSS sticky instead of a JS fixed layer", () => {
  // 曾经由 JS 量视口坐标切成 position:fixed，并用 spacer 占位；这种独立浮层会横向撑开、
  // 还会被 section 的入场 transform 当成包含块。现在只靠 CSS sticky，不应再出现这些写法。
  assert.doesNotMatch(page, /verify-sticky-toolbar-spacer/);
  assert.doesNotMatch(page, /stickyToolbarRef|stickySpacerRef|isStickyToolbar/);
  assert.doesNotMatch(page, /position = 'fixed'/);
  assert.match(pageCss, /\.verify-sticky-toolbar\s*\{[^}]*position:\s*sticky/);
  assert.match(pageCss, /\.verify-sticky-toolbar\s*\{[^}]*top:\s*calc\(var\(--workspace-topbar-height/);
});

test("SKU editor renders captured SKU images and keeps each variant attribute visible", () => {
  assert.match(page, /variantPresentation\(variant,\s*legacyTemuCurrency,/);
  assert.match(page, /className="verify-sku-image"/);
  assert.match(page, /referrerPolicy="no-referrer"/);
  assert.match(page, /className="verify-variant-attributes"/);
  assert.match(page, /presentation\.attributes\.map/);
  assert.match(page, /className="verify-variant-attribute"/);
});

// 执行生产 TSX 中的函数与保存回调；仅替换 React hooks 和请求边界。
function loadSkuModule(path: string, suffix: string, dependencies: Record<string, any> = {}) {
  const source = readFileSync(new URL(path, import.meta.url), "utf8");
  const compiled = ts.transpileModule(source + suffix, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const exports: Record<string, any> = {};
  new Function("require", "exports", "document", compiled)((name: string) => {
    if (dependencies[name]) return dependencies[name];
    if (name === "react/jsx-runtime" || name === "react") return require(name);
    return dependencies;
  }, exports, { body: {} });
  return exports;
}

function editorHarness(draft: any, edit: any) {
  const state: Record<number, any> = { 1: [draft], 10: { [draft.id]: edit } };
  const requests: any[] = [];
  let cursor = 0;
  let response = draft;
  const react = {
    useState(initial: any) {
      const index = cursor++;
      if (!(index in state)) state[index] = typeof initial === "function" ? initial() : initial;
      return [state[index], (value: any) => { state[index] = typeof value === "function" ? value(state[index]) : value; }];
    },
    useEffect() {}, useMemo: (fn: any) => fn(), useRef: () => ({ current: null }),
  };
  const instrumented = page.replace('  const isPoolEmpty = totalDrafts === 0;', `
    return { saveOneDraft, applySavedDraft, baseDeletes, saveSkuDeletes, handleProcess };
    const isPoolEmpty = totalDrafts === 0;`);
  const compiled = ts.transpileModule(instrumented, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const exports: any = {};
  new Function("require", "exports", "document", compiled)((name: string) => {
    if (name === "react") return react;
    if (name === "react/jsx-runtime") return require(name);
    return {
      productProcessingApiContext: () => ({}),
      useChangePoller() {},
      ppRequest: async (_ctx: any, _url: any, options: any) => { requests.push(options.body); return { draft: response }; },
    };
  }, exports, { body: {} });
  return {
    state, requests,
    respond: (next: any) => { response = next; },
    render: () => { cursor = 0; return exports.ProductProcessingVerifyPage({}); },
  };
}

const skuHelpers = loadSkuModule('./ProductProcessingVerifyPage.tsx',
  '\nexports.helpers = { managementVariants, initialDraftEdit, draftDirty, mergeSavedDraft, effectiveVariants };').helpers;
const variants = [
  { sku_id: 'a', attributes: { color: '红' } },
  { sku_id: 'b', attributes: { color: '蓝' } },
  { sku_id: 'c', attributes: { color: '绿' } },
];
function sampleDraft() {
  return { id: 7, title: '原标题', image_url: 'old.jpg', status: 'draft', raw_payload: {
    source_variant_records_all: variants, source_variant_records: variants.slice(0, 2),
    sku_name_edits: { c: '绿色改名' }, sku_name_deletes: ['c'], source_title: '来源标题',
  } };
}

test('管理列表优先完整基准，包括显式空数组；活跃计数仍按 active 扣本地删除', () => {
  const draft = sampleDraft();
  assert.equal(skuHelpers.managementVariants(draft).length, 3);
  assert.equal(skuHelpers.effectiveVariants(draft, ['a']).length, 1);
  assert.equal(skuHelpers.effectiveVariants(draft, []).length, 2);
  assert.deepEqual(skuHelpers.managementVariants({ raw_payload: { source_variant_records_all: [], source_variant_records: variants } }), []);
  assert.equal(skuHelpers.managementVariants({ raw_payload: { source_variant_records: variants } }).length, 3);
});

test('完整目标集合比较：保存重开不 dirty，恢复为空或清空改名也 dirty', () => {
  const draft = sampleDraft();
  const edit = skuHelpers.initialDraftEdit(draft);
  assert.equal(skuHelpers.draftDirty(draft, { 7: edit }), false);
  assert.equal(skuHelpers.draftDirty(draft, { 7: { ...edit, skuDeletes: [] } }), true);
  assert.equal(skuHelpers.draftDirty(draft, { 7: { ...edit, skuEdits: {} } }), true);
  assert.equal(skuHelpers.draftDirty(draft, { 7: { ...edit, skuEdits: { c: '另一个名称' } } }), true);
});

test('真实保存回调提交恢复后的完整集合/id改名，并合并服务端 raw 后重开', async () => {
  const draft = sampleDraft();
  const edit = { ...skuHelpers.initialDraftEdit(draft), skuDeletes: [] };
  const harness = editorHarness(draft, edit);
  harness.respond({ ...draft, raw_payload: { source_variant_records_all: variants, source_variant_records: variants, sku_name_edits: edit.skuEdits, sku_name_deletes: [] } });
  let actions = harness.render();
  assert.deepEqual(actions.baseDeletes(7), []);
  const saved = await actions.saveOneDraft(draft);
  assert.deepEqual(harness.requests[0].sku_name_deletes, []);
  assert.deepEqual(harness.requests[0].sku_name_edits, { c: '绿色改名' });
  actions.applySavedDraft(saved);
  assert.equal(harness.state[1][0].raw_payload.source_title, '来源标题');
  assert.equal(harness.state[1][0].raw_payload.source_variant_records.length, 3);
  assert.equal(harness.state[10][7], undefined);
  const reopened = skuHelpers.initialDraftEdit(harness.state[1][0]);
  assert.deepEqual(reopened.skuDeletes, []);
  assert.equal(skuHelpers.draftDirty(harness.state[1][0], { 7: reopened }), false);
  reopened.skuDeletes = ['c'];
  harness.state[10][7] = reopened;
  harness.respond(draft);
  actions = harness.render();
  actions.applySavedDraft(await actions.saveOneDraft(harness.state[1][0]));
  assert.deepEqual(skuHelpers.initialDraftEdit(harness.state[1][0]).skuDeletes, ['c']);
});

test('批量SKU保存采用服务端 active/all，保留未保存标题和主图并发送显式空改名', async () => {
  const draft = sampleDraft();
  const edit = { ...skuHelpers.initialDraftEdit(draft), title: '未保存标题', imageUrl: 'pending.jpg', skuEdits: {}, skuDeletes: [] };
  const harness = editorHarness(draft, edit);
  harness.respond({ ...draft, raw_payload: { source_variant_records_all: variants, source_variant_records: variants.slice(1), sku_name_edits: {}, sku_name_deletes: ['a'] } });
  await harness.render().saveSkuDeletes(7, ['a']);
  assert.deepEqual(harness.requests[0], { sku_name_deletes: ['a'], sku_name_edits: {} });
  assert.deepEqual(harness.state[1][0].raw_payload.source_variant_records, variants.slice(1));
  assert.equal(harness.state[1][0].raw_payload.source_title, '来源标题');
  assert.equal(harness.state[10][7].title, '未保存标题');
  assert.equal(harness.state[10][7].imageUrl, 'pending.jpg');
  assert.deepEqual(harness.state[10][7].skuDeletes, ['a']);
});

test('批量已有删除集合、同标签稳定ID与范围删除都至少保留一个，keep不恢复旧删除', () => {
  const batch = loadSkuModule('../components/SkuBatchManager.tsx',
    '\nexports.helpers = { draftVariants, nextDeletes, nextRangeDeletes, variantDeleted };', {
      variantLabel: (v: any) => Object.values(v.attributes || {}).join('/'),
      variantKey: (v: any) => v.sku_id,
    }).helpers;
  const base = new Set(['c']);
  const next = batch.nextDeletes(variants, new Set(['a', 'b']), base, 'delete');
  assert.ok(next.includes('c'));
  assert.equal(variants.filter((v) => !batch.variantDeleted(v, new Set(next))).length, 1);
  const range = batch.nextRangeDeletes(variants, base, 1, 3);
  assert.ok(range.includes('c'));
  assert.equal(variants.filter((v) => !batch.variantDeleted(v, new Set(range))).length, 1);
  assert.equal(batch.nextDeletes(variants, new Set(['c']), base, 'keep'), null);
  assert.deepEqual(batch.nextDeletes(variants, new Set(['a', 'c']), base, 'keep'), ['c', 'b']);
  const duplicates = variants.map((v) => ({ ...v, attributes: { color: '同规格' } }));
  assert.equal(batch.nextDeletes(duplicates, new Set(['a', 'b', 'c']), new Set(), 'delete').length, 2);
  assert.deepEqual(batch.draftVariants({ raw_payload: { source_variant_records_all: [], source_variant_records: variants } }), []);
});

test('无ID拆轴SKU使用服务端归一label，删除/恢复/改名保存重开保持canonical', async () => {
  // attributes 已由服务端拆轴；前端不再实现拆轴算法。
  const normalized = [
    { attributes: { color: '红', size: 'M' } },
    { attributes: { color: '蓝', size: 'L' } },
  ];
  const draft = { ...sampleDraft(), raw_payload: {
    source_variant_records_all: normalized, source_variant_records: normalized,
    sku_name_edits: {}, sku_name_deletes: [],
  } };
  const edit = { ...skuHelpers.initialDraftEdit(draft), skuEdits: { '红/M': '红色中码' }, skuDeletes: ['红/M'] };
  const harness = editorHarness(draft, edit);
  harness.respond({ ...draft, raw_payload: { ...draft.raw_payload, source_variant_records: normalized.slice(1), sku_name_edits: edit.skuEdits, sku_name_deletes: edit.skuDeletes } });
  let actions = harness.render();
  actions.applySavedDraft(await actions.saveOneDraft(draft));
  assert.deepEqual(harness.requests[0].sku_name_edits, { '红/M': '红色中码' });
  let saved = harness.state[1][0];
  const reopened = skuHelpers.initialDraftEdit(saved);
  assert.deepEqual(reopened.skuDeletes, ['红/M']);
  assert.deepEqual(reopened.skuEdits, { '红/M': '红色中码' });
  assert.deepEqual(skuHelpers.managementVariants(saved)[0].attributes, { color: '红', size: 'M' });
  harness.state[10][7] = { ...reopened, skuDeletes: [], skuEdits: { '红/M': '恢复后改名' } };
  harness.respond({ ...draft, raw_payload: { ...draft.raw_payload, sku_name_edits: { '红/M': '恢复后改名' } } });
  actions = harness.render();
  actions.applySavedDraft(await actions.saveOneDraft(saved));
  saved = harness.state[1][0];
  assert.deepEqual(harness.requests[1].sku_name_deletes, []);
  assert.deepEqual(skuHelpers.initialDraftEdit(saved).skuEdits, { '红/M': '恢复后改名' });
  assert.equal(skuHelpers.effectiveVariants(saved, []).length, 2);
});

test('无ID空属性的批量条件/范围删除和active计数统一使用management原序index', async () => {
  const empty = [{ attributes: {} }, { attributes: {} }, { attributes: {} }];
  const batch = loadSkuModule('../components/SkuBatchManager.tsx',
    '\nexports.helpers = { nextDeletes, nextRangeDeletes };', {
      variantLabel: () => '', variantKey: () => '',
    }).helpers;
  assert.deepEqual(batch.nextDeletes(empty, new Set(['0', '1', '2']), new Set(['0']), 'delete'), ['0', '1']);
  assert.deepEqual(batch.nextRangeDeletes(empty, new Set(['0']), 1, 3), ['0', '1']);
  assert.deepEqual(batch.nextDeletes(empty, new Set(['0']), new Set(['0']), 'keep'), null);
  const draft = { ...sampleDraft(), raw_payload: { source_variant_records_all: empty, source_variant_records: empty.slice(1), sku_name_deletes: ['0'] } };
  assert.equal(skuHelpers.effectiveVariants(draft, ['0']).length, 2);
  assert.equal(skuHelpers.effectiveVariants(draft, ['0', '2']).length, 1);
  const harness = editorHarness(draft, { ...skuHelpers.initialDraftEdit(draft), skuDeletes: ['0', '1', '2'] });
  await assert.rejects(harness.render().saveOneDraft(draft), /至少保留 1 个 SKU/);
});

test('单件抽屉保存重开后能恢复已删除SKU，末个SKU不可删除，无SKU仍为自然单品', async () => {
  const state: any[] = [];
  let cursor = 0;
  const requests: any[] = [];
  let saved: any;
  let response: any;
  const draft = sampleDraft();
  const component = loadSkuModule('../components/MarketingSkuDrawer.tsx', '', {
    react: { useState(initial: any) {
      const index = cursor++;
      if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial;
      return [state[index], (value: any) => { state[index] = typeof value === 'function' ? value(state[index]) : value; }];
    } },
    createPortal: (element: any) => element,
    productProcessingApiContext: () => ({}),
    ppRequest: async (_ctx: any, _url: any, options: any) => { requests.push(options.body); return { draft: response }; },
    variantPresentation: (v: any) => ({ label: Object.values(v.attributes || {}).join('/'), attributes: [], imageUrl: '', priceLabel: '' }),
  });
  const render = (value = draft) => {
    cursor = 0;
    return component.MarketingSkuDrawer({ draft: value, onClose() {}, onSaved(next: any) { saved = next; } });
  };
  const elements = (root: any): any[] => {
    if (Array.isArray(root)) return root.flatMap(elements);
    if (!root || typeof root !== 'object') return [];
    return [root, ...elements(root.props?.children)];
  };
  let tree = render();
  const restored = elements(tree).find((e) => e.type === 'button' && e.props.children === '恢复');
  assert.ok(restored);
  restored.props.onClick();
  tree = render();
  response = { ...draft, raw_payload: { ...draft.raw_payload, source_variant_records: variants, sku_name_deletes: [] } };
  await elements(tree).find((e) => e.type === 'button' && e.props.children === '保存').props.onClick();
  // onClick 使用 void save()；等请求后的回调执行。
  await Promise.resolve();
  assert.deepEqual(requests[0].sku_name_deletes, []);
  assert.deepEqual(requests[0].sku_name_edits, { c: '绿色改名' });
  assert.ok(saved);
  state.length = 0;
  tree = render(saved);
  assert.equal(elements(tree).filter((e) => e.type === 'button' && e.props.children === '恢复').length, 0);
  state.length = 0;
  tree = render({ ...draft, raw_payload: { ...draft.raw_payload, sku_name_deletes: ['a', 'c'] } });
  const lastDelete = elements(tree).find((e) => e.type === 'button' && e.props.children === '删除');
  assert.equal(lastDelete.props.disabled, true);
  lastDelete.props.onClick();
  assert.deepEqual(state[1], ['a', 'c']);
  state.length = 0;
  tree = render({ ...draft, raw_payload: { source_variant_records_all: [], source_variant_records: variants } });
  assert.ok(elements(tree).some((e) => e.type === 'p' && e.props.children === '该草稿没有 SKU（单规格）。'));
});
