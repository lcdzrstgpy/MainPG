import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import { stableStringify } from '../data/precheckFinalizeRequest.ts';
import {
  addAssets,
  capturePrecheckEditBaseline,
  restoreRemovedAsset,
} from "../data/precheckImageModel.ts";

const page = readFileSync(new URL("./ProductProcessingPrecheckPage.tsx", import.meta.url), "utf8");
const api = readFileSync(new URL("../api/productProcessingApi.ts", import.meta.url), "utf8");
const types = readFileSync(new URL("../types/index.ts", import.meta.url), "utf8");
const styles = readFileSync(new URL("../styles/ProductProcessingVerifyPage.css", import.meta.url), "utf8");

const syntax = ts.createSourceFile("precheck.tsx", page, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);

function declarationOf(name) {
  let declaration;
  function visit(node) {
    if (!declaration && ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.name.text === name) {
      declaration = node;
    }
    ts.forEachChild(node, visit);
  }
  visit(syntax);
  assert.ok(declaration, `missing page function: ${name}`);
  return declaration;
}

function pageFunction(name, bindings) {
  const source = `const ${declarationOf(name).getText(syntax)};`;
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.None },
  });
  return new Function(...Object.keys(bindings), `${outputText}\nreturn ${name};`)(...Object.values(bindings));
}

function editHarness() {
  const manifest = {
    main_asset_id: "a",
    carousel_asset_ids: ["a"],
    detail_asset_ids: [],
    library_asset_ids: [],
    semantic_asset_ids: { "carousel.hero": "a" },
  };
  const items = [
    { product_draft_id: 11, item_id: 1, preview_revision: 0, result_version: "", title: "first" },
    { product_draft_id: 22, item_id: 2, preview_revision: 7, result_version: "result-7", title: "second" },
  ].map((item) => ({ ...item, assets: [], image_manifest: manifest, overrides: {} }));
  let edits = {};
  const bindings = {
    allItems: items,
    itemOfDraft: (draftId) => items.find((item) => item.product_draft_id === draftId),
    setEdits: (update) => { edits = update(edits); },
    capturePrecheckEditBaseline,
    addAssets,
    restoreRemovedAsset,
    cloneManifest: structuredClone,
    mergeAssets: (...groups) => groups.flatMap((assets) => assets ?? []),
    ALLOWED_UPLOAD_TYPES: new Set(["image/png"]),
    MAX_UPLOAD_BYTES: 1024,
    MAX_UPLOAD_FILES: 20,
    setPendingUploads: () => {},
    ctx: {},
    taskId: 1,
    uploadPreviewAssets: async () => ({ assets: [{ id: "uploaded", preview_url: "/uploaded" }] }),
    importPreviewAssetFromUrl: async () => ({ asset: { id: "imported", preview_url: "/imported" } }),
    assetThumbUrl: (asset) => asset.preview_url,
    window: { location: { origin: "https://local.example" } },
    undoSnackbar: {
      draftId: 11,
      expiresAt: Date.now() + 60_000,
      undo: { target: "detail", assetId: "removed", originalIndex: 0, previousMainAssetId: "a" },
    },
    setUndoSnackbar: () => {},
    notify: () => {},
    fail: (error) => { throw error; },
    editFor: (item) => edits[item.product_draft_id] ?? {},
    effectiveCoreFields: () => ({}),
    effectiveManifest: (item) => edits[item.product_draft_id]?.imageManifest ?? item.image_manifest,
    effectiveQcAcceptedAssetIds: () => [],
    effectiveShippingPackageOverrides: () => ({}),
    effectiveVariantImageMode: () => "auto",
    effectiveExcludedVariants: () => [],
    effectiveVariantImageOverrides: () => ({}),
  };
  return { items, bindings, edits: () => edits, run: (name) => pageFunction(name, bindings) };
}

const editCases = [
  ["setEdit", (run) => run(11, { title: "local title" })],
  ["applyVariantImageMode", (run) => run("main", [11, 22])],
  ["applyVariantExclusion", (run) => run([{ draftId: 11, variantKey: "sku" }, { draftId: 22, variantKey: "sku" }], true)],
  ["applyVariantImageOverrides", (run) => run([{ draftId: 11, variantKey: "sku", value: "a" }, { draftId: 22, variantKey: "sku", value: "a" }])],
  ["uploadVariantCrop", (run) => run(11, { type: "image/png", size: 1 })],
  ["prepareVariantCropSrc", (run) => run(11, "https://external.example/image.png")],
  ["uploadAssets", (run) => run(11, "detail", [{ type: "image/png", size: 1 }])],
  ["restoreUndo", (run) => run()],
];

for (const [name, apply] of editCases) {
  test(`${name} captures each item's first baseline and keeps it in payloads after refresh`, async () => {
    const harness = editHarness();
    await apply(harness.run(name));
    const editedIds = Object.keys(harness.edits()).map(Number);
    assert.ok(editedIds.includes(11));
    if (name.startsWith("applyVariant")) assert.deepEqual(editedIds, [11, 22]);
    const originalBaselines = structuredClone(harness.edits());
    for (const draftId of editedIds) {
      const item = harness.bindings.itemOfDraft(draftId);
      assert.equal(originalBaselines[draftId].basePreviewRevision, item.preview_revision);
      assert.equal(originalBaselines[draftId].baseResultVersion, item.result_version);
    }
    const oldManifest = structuredClone(harness.edits()[11].imageManifest);
    for (const item of harness.items) {
      item.preview_revision += 1;
      item.result_version = `refreshed-${item.product_draft_id}`;
      item.image_manifest = { ...item.image_manifest, detail_asset_ids: ["other-tab"] };
    }
    const collect = harness.run("collectDesiredState");
    for (const item of harness.items) {
      const payload = collect(item);
      const original = originalBaselines[item.product_draft_id];
      assert.equal(payload.expected_preview_revision, original?.basePreviewRevision ?? item.preview_revision);
      assert.equal(payload.expected_result_version, original?.baseResultVersion ?? item.result_version);
    }
    if (oldManifest) assert.deepEqual(collect(harness.items[0]).overrides.image_manifest_v2, oldManifest);
    await apply(harness.run(name));
    for (const draftId of editedIds) {
      assert.equal(harness.edits()[draftId].basePreviewRevision, originalBaselines[draftId].basePreviewRevision);
      assert.equal(harness.edits()[draftId].baseResultVersion, originalBaselines[draftId].baseResultVersion);
    }
  });
}

test("setEdit patches cannot replace an already captured baseline", () => {
  const harness = editHarness();
  const setEdit = harness.run("setEdit");
  setEdit(11, { title: "first" });
  setEdit(11, { title: "next", basePreviewRevision: 99, baseResultVersion: "forged" });
  assert.equal(harness.edits()[11].basePreviewRevision, 0);
  assert.equal(harness.edits()[11].baseResultVersion, "");
  assert.equal(harness.edits()[11].title, "next");
});

test("a new edit after clearing edits captures the current version", () => {
  const harness = editHarness();
  harness.run("setEdit")(11, { title: "old" });
  harness.items[0].preview_revision = 9;
  harness.items[0].result_version = "latest";
  harness.bindings.setEdits(() => ({}));
  harness.run("setEdit")(11, { title: "new" });
  assert.equal(harness.run("collectDesiredState")(harness.items[0]).expected_preview_revision, 9);
  assert.equal(harness.edits()[11].baseResultVersion, "latest");
});

test("all non-clearing setEdits paths capture baselines and refresh paths do not rebase edits", () => {
  const writeOwners = [];
  function visit(node, owner) {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer && ts.isArrowFunction(node.initializer)) {
      owner = node.name.text;
    }
    if (ts.isCallExpression(node) && node.expression.getText(syntax) === "setEdits") {
      const argument = node.arguments[0];
      if (ts.isObjectLiteralExpression(argument)) {
        assert.equal(argument.properties.length, 0, "only an empty edit reset may skip baseline capture");
      } else {
        if (owner === 'applyFinalizedState') return;
        writeOwners.push(owner);
        assert.match(node.getText(syntax), /capturePrecheckEditBaseline\(item, (?:previous\[draftId\]|current)\)/);
      }
    }
    ts.forEachChild(node, (child) => visit(child, owner));
  }
  visit(syntax);
  assert.deepEqual(writeOwners.sort(), editCases.map(([name]) => name).sort());
  assert.match(declarationOf("load").getText(syntax), /if \(!preserveLocalEdits\) setEdits\(\{\}\)/);
  for (const name of ["load", "mergePreviewMedia", "hydrateAllMedia", "reloadAfterStale"]) {
    assert.doesNotMatch(declarationOf(name).getText(syntax), /capturePrecheckEditBaseline|basePreviewRevision\s*[:=]|baseResultVersion\s*[:=]/);
  }
  assert.match(declarationOf("reloadAfterStale").getText(syntax), /load\(true\)/);
  assert.match(declarationOf("reloadAfterStale").getText(syntax), /旧编辑及其原版本基线仍保留/);
  assert.match(page, /\.map\(collectDesiredState\)/);
  assert.match(page, /exportableItems\.map\(collectDesiredState\)/);
});

test('clearing saved SKU image replacements stays cleared through collection and refresh', () => {
  const harness = editHarness();
  for (const item of harness.items) item.overrides.variant_image_overrides = { sku: 'old', untouched: 'keep' };
  const effective = pageFunction('effectiveVariantImageOverrides', { editFor: harness.bindings.editFor });
  harness.bindings.effectiveVariantImageOverrides = effective;
  harness.run('applyVariantImageOverrides')([
    { draftId: 11, variantKey: 'sku', value: '' },
    { draftId: 22, variantKey: 'sku', value: '' },
  ]);
  for (const item of harness.items) {
    assert.equal(harness.edits()[item.product_draft_id].variantImageOverrides.sku, '');
    assert.deepEqual(harness.run('collectDesiredState')(item).overrides.variant_image_overrides, { untouched: 'keep' });
    item.preview_revision += 1;
    assert.deepEqual(effective(item), { untouched: 'keep' });
  }
});

for (const mode of ['unchanged', 'new-edit', 'other-tab', 'other-baseline', 'new-result', 'receipt-already-refreshed']) {
  test(`finalize receipt synchronizes only its own saved baseline: ${mode}`, () => {
    const harness = editHarness();
    harness.run('setEdit')(11, { title: 'submitted' });
    const submittedEdits = harness.edits();
    const submitted = harness.run('collectDesiredState')(harness.items[0]);
    let preview = { items: structuredClone(harness.items) };
    const previewRef = { current: preview };
    const version = { current: 0 };
    if (mode === 'new-edit' || mode === 'other-baseline') {
      harness.bindings.setEdits((current) => ({ ...current, 11: { ...current[11], title: 'typed later',
        ...(mode === 'other-baseline' ? { basePreviewRevision: 80 } : {}) } }));
    }
    if (mode === 'other-tab') preview.items[0].preview_revision = 90;
    if (mode === 'new-result') preview.items[0].result_version = 'other-result';
    const run = { saved_items: [{ product_draft_id: 11, preview_revision: 1, result_version: '',
      overrides: { title: 'submitted', description: '', core_fields: {} }, manifest: harness.items[0].image_manifest }] };
    if (mode === 'receipt-already-refreshed') {
      preview.items[0].preview_revision = 1;
      preview.items[0].overrides = structuredClone(run.saved_items[0].overrides);
    }
    const apply = pageFunction('applyFinalizedState', { ...harness.bindings, previewRef, stableStringify,
      previewVersionRef: version, setPreview: (update) => { preview = update(preview); } });
    apply(run, [submitted], submittedEdits);
    if (mode === 'other-tab' || mode === 'new-result') {
      assert.equal(version.current, 0);
      assert.equal(harness.edits()[11], submittedEdits[11]);
    } else {
      assert.equal(preview.items[0].preview_revision, 1);
      assert.equal(preview.items[0].title, 'submitted');
      assert.equal(preview.items[1].preview_revision, 7);
      const nextPayload = harness.run('collectDesiredState')(preview.items[0]);
      assert.equal(nextPayload.expected_preview_revision, mode === 'other-baseline' ? 80 : 1);
      assert.equal(nextPayload.overrides.title, mode === 'new-edit' || mode === 'other-baseline' ? 'typed later' : 'submitted');
      if (mode === 'unchanged' || mode === 'receipt-already-refreshed') assert.equal(harness.edits()[11], undefined);
      else {
        assert.equal(harness.edits()[11].title, 'typed later');
        assert.equal(harness.edits()[11].basePreviewRevision, mode === 'other-baseline' ? 80 : 1);
      }
    }
  });
}

test('finalize receipt retains newly added assets and projects saved QC acceptance after clearing edits', () => {
  const harness = editHarness();
  const uploaded = { id: 'uploaded', media_asset_id: 'new-media', preview_url: '/uploaded' };
  harness.items[0].assets = [{ id: 'a', media_asset_id: 'old-media', qc_user_accepted: true }];
  harness.run('setEdit')(11, { addedAssets: [uploaded] });
  const submitted = harness.run('collectDesiredState')(harness.items[0]);
  const submittedEdits = harness.edits();
  let preview = { items: structuredClone(harness.items) };
  const previewRef = { current: preview };
  const apply = pageFunction('applyFinalizedState', { ...harness.bindings, previewRef, stableStringify,
    previewVersionRef: { current: 0 }, setPreview: (update) => { preview = update(preview); } });
  apply({ saved_items: [{ product_draft_id: 11, preview_revision: 1, result_version: '',
    overrides: { qc_user_acceptances: [{ media_asset_id: 'new-media', confirmed_at: 'saved-time' }] },
    manifest: harness.items[0].image_manifest,
  }] }, [submitted], submittedEdits);
  assert.equal(harness.edits()[11], undefined);
  assert.equal(preview.items[0].assets.length, 2);
  assert.equal(preview.items[0].assets[0].qc_user_accepted, false);
  assert.equal(preview.items[0].assets[0].qc_user_accepted_at, '');
  assert.equal(preview.items[0].assets[1].id, 'uploaded');
  assert.equal(preview.items[0].assets[1].qc_user_accepted, true);
  assert.equal(preview.items[0].assets[1].qc_user_accepted_at, 'saved-time');
});

test('only the finalize submission receipt may synchronize edits, never polling or history', () => {
  const start = declarationOf('startFinalize').getText(syntax);
  assert.match(start, /const submittedEdits = edits;/);
  assert.match(start, /applyFinalizedState\(run, request\.items, submittedEdits\)/);
  assert.doesNotMatch(declarationOf('acceptFinalizeRun').getText(syntax), /applyFinalizedState|setEdits/);
  assert.doesNotMatch(declarationOf('retryFinalize').getText(syntax), /applyFinalizedState|setEdits/);
});

test('shared failed images mark every affected draft without refreshing assets', () => {
  const useMemo = (factory) => factory();
  const ids = pageFunction('failedDraftIds', { useMemo, finalizeRun: { errors: [{ product_draft_id: 11, affected_assets: [
    { asset_id: 'a', product_draft_id: 11 }, { asset_id: 'b', product_draft_id: 22 },
  ] }, { code: 'export_error' }] } });
  assert.deepEqual([...ids], [11, 22]);
  const itemHasFailure = pageFunction('itemHasFailure', { useCallback: (callback) => callback, failedDraftIds: ids });
  assert.equal(itemHasFailure({ product_draft_id: 22, assets: [], exportable: true }), true);
  assert.equal(itemHasFailure({ product_draft_id: 33, assets: [], exportable: true }), false);
});

test('excluding shared publication failures includes not-yet-loaded drafts and skips excluded ones', async () => {
  let applied;
  const exclude = pageFunction('excludeFailedItems', {
    allItems: [{ product_draft_id: 11, skc: 'loaded' }], excludedItems: [{ product_draft_id: 33 }],
    failedDraftIds: new Set([11, 22, 33]), itemHasFailure: () => true,
    window: { confirm: () => true },
    applyExclusion: async (ids, excluded) => { applied = { ids, excluded }; },
  });
  await exclude();
  assert.deepEqual(applied, { ids: [11, 22], excluded: true });
});

test("precheck renders editable matched SKU package measurements and keeps unmatched rows display-only", () => {
  assert.match(page, /SKU 包装件重尺/);
  assert.match(page, /effectiveShippingPackageRecords/);
  assert.match(page, /setShippingPackageField/);
  assert.match(page, /const editable = isEditableShippingPackageRecord\(record\);/);
  assert.match(page, /const recordDisabled = mutationsLocked \|\| !editable;/);
  assert.match(page, /规格/);
  assert.match(page, /体积\(cm³\)/);
  assert.match(page, /匹配状态\/来源/);
});

test("preview save payload sends SKU package overrides without replacing source records", () => {
  assert.match(api, /shipping_package_records\?: Record<string, ShippingPackageRecordOverride>/);
  assert.match(types, /shipping_package_records\?: ShippingPackageRecord\[\]/);
  assert.match(types, /shipping_package_records\?: Record<string, ShippingPackageRecordOverride>/);
  assert.match(page, /shipping_package_records: effectiveShippingPackageOverrides\(item\)/);
});

test("precheck only keeps overrides for matched source SKU package rows with valid keys", () => {
  assert.match(page, /const isEditableShippingPackageRecord = \(record: ShippingPackageRecord\): boolean =>/);
  assert.match(page, /record\.match_status === 'matched' && record\.variant_key\.trim\(\)\.length > 0/);
  assert.match(page, /Object\.fromEntries\(\s*Object\.entries\(combined\)\.filter/);
  assert.match(page, /sourceRecords\.some\(\s*\(record\) => isEditableShippingPackageRecord\(record\) && record\.variant_key === variantKey/);
  assert.match(page, /shipping_package_records: effectiveShippingPackageOverrides\(item\),/);
});

test("precheck edits package volume for matched SKU rows", () => {
  assert.match(page, /\['length_cm', 'width_cm', 'height_cm', 'volume_cm3'\] as const/);
  assert.match(page, /setShippingPackageField\(draftId, record\.variant_key, field, event\.target\.value\)/);
});

test("precheck highlights variant translations that retained their original value", () => {
  assert.match(types, /variant_translation_review_values\?: string\[\]/);
  assert.match(page, /item\.variant_translation_review_values\?\.length/);
  assert.match(page, /规格翻译待确认/);
  assert.match(page, /系统已保留原值，请在导出前人工修改/);
  assert.match(styles, /\.precheck-variant-review\s*\{/);
  assert.match(styles, /border:\s*1px solid #f1b8bd/);
  assert.match(styles, /background:\s*#fff5f6/);
});
