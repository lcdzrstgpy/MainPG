import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

function readSource(relativePath: string): string {
  return readFileSync(new URL(relativePath, import.meta.url), "utf-8");
}

const managerSource = readSource("../components/PrecheckImageManager.tsx");
const sourcePoolSource = readSource("../components/PrecheckSourcePool.tsx");
const materialLibrarySource = readSource("../components/PrecheckMaterialLibrary.tsx");
const pageSource = readSource("../pages/ProductProcessingPrecheckPage.tsx");
const apiSource = readSource("../api/productProcessingApi.ts");

test("precheck renders source pool before processed material library", () => {
  assert.match(sourcePoolSource, /处理前图片池/);
  assert.match(materialLibrarySource, /处理后素材库/);
  const sourceRender = managerSource.indexOf("<PrecheckSourcePool");
  const libraryRender = managerSource.indexOf("<PrecheckMaterialLibrary");
  assert.ok(sourceRender >= 0 && libraryRender >= 0);
  assert.ok(sourceRender < libraryRender, "处理前图片池应渲染在处理后素材库之前");
  assert.doesNotMatch(managerSource, /统一素材状态/);
});

test("source-pool cards only promote to library", () => {
  assert.match(sourcePoolSource, /加入素材库/);
  assert.doesNotMatch(sourcePoolSource, /设为主图/);
  assert.doesNotMatch(sourcePoolSource, /加入轮播/);
});

test("gallery, sku and detail source groups are expanded by default", () => {
  assert.match(sourcePoolSource, /gallery: true/);
  assert.match(sourcePoolSource, /sku: true/);
  assert.match(sourcePoolSource, /detail: true/);
  assert.match(sourcePoolSource, /aria-expanded=\{expanded\}/);
  assert.match(sourcePoolSource, /\{expanded \? "收起" : "展开"\}/);
});

test("main is rendered as carousel item one instead of a separate panel", () => {
  assert.match(managerSource, /轮播图.*第 1 张即主图/s);
  assert.doesNotMatch(managerSource, /precheck-main-section/);
});

test("QC-failed material requires explicit per-asset confirmation while retaining its warning", () => {
  assert.match(materialLibrarySource, /asset\.text_review_status === "qc_failed"/);
  assert.match(materialLibrarySource, /precheck-qc-failed-flag/);
  assert.match(materialLibrarySource, /质检未通过/);
  assert.match(materialLibrarySource, /我仍要使用/);
  assert.match(materialLibrarySource, /已确认使用（点击撤销）/);
  assert.match(materialLibrarySource, /disabled=\{disabled \|\| !inExport\}/);
  assert.match(materialLibrarySource, /aria-pressed=\{qcAcceptedAssetIds\.includes\(asset\.id\)\}/);
  assert.match(materialLibrarySource, /onClick=\{\(\) => onToggleQcAcceptance\(asset\.id\)\}/);
  assert.match(managerSource, /onToggleQcAcceptance=\{onToggleQcAcceptance\}/);
});

test("save, finalize and dirty tracking share the effective QC acceptance payload", () => {
  assert.match(apiSource, /qc_user_accepted_asset_ids\?: string\[\]/);
  assert.match(pageSource, /qcAcceptedAssetIds\?: string\[\]/);
  assert.match(pageSource, /qc_user_accepted_asset_ids: effectiveQcAcceptedAssetIds\(item\)/);
  assert.match(pageSource, /qc_user_accepted_asset_ids: collectQcAcceptedAssetIds\(item\.assets, item\.image_manifest\)/);
  assert.match(pageSource, /stableStringify\(collectDesiredState\(item\)\.overrides\) !== stableStringify\(initial\.overrides\)/);
  assert.match(pageSource, /qcAcceptedAssetIds: toggleQcAcceptance\(assets, manifest, effectiveQcAcceptedAssetIds\(item\), assetId\)/);
  assert.match(pageSource, /\.map\(collectDesiredState\);[\s\S]*?saveProductPreview/);
  assert.match(pageSource, /exportableItems\.map\(collectDesiredState\)/);
});
