import assert from "node:assert/strict";
import test from "node:test";
import type { PreviewImageAsset } from "../types/index.ts";
import {
  addAssets,
  assetFullUrl,
  assetThumbUrl,
  capturePrecheckEditBaseline,
  collectQcAcceptedAssetIds,
  toggleQcAcceptance,
  moveAsset,
  promoteToLibrary,
  removeAsset,
  removeFromLibrary,
  restoreRemovedAsset,
  selectMainAsset,
} from "./precheckImageModel.ts";

test("edit baselines keep their first revision and result version across refreshes", () => {
  const original = { preview_revision: 4, result_version: "result-4" };
  const baseline = capturePrecheckEditBaseline(original, undefined);
  assert.deepEqual(baseline, { basePreviewRevision: 4, baseResultVersion: "result-4" });
  assert.deepEqual(
    capturePrecheckEditBaseline({ preview_revision: 5, result_version: "result-5" }, baseline),
    baseline,
  );
  assert.deepEqual(original, { preview_revision: 4, result_version: "result-4" });
});

test("zero revisions and empty result versions are valid captured baselines", () => {
  const baseline = capturePrecheckEditBaseline({ preview_revision: 0, result_version: "" }, {});
  assert.deepEqual(
    capturePrecheckEditBaseline({ preview_revision: 1, result_version: "next" }, baseline),
    { basePreviewRevision: 0, baseResultVersion: "" },
  );
});

const base = {
  main_asset_id: "a",
  carousel_asset_ids: ["a", "b", "c"],
  detail_asset_ids: ["d"],
  library_asset_ids: [],
  semantic_asset_ids: { "carousel.hero": "a" },
};

test("carousel add appends and never replaces main", () => {
  assert.deepEqual(addAssets(base, "carousel", ["x", "y"]), {
    ...base,
    carousel_asset_ids: ["a", "b", "c", "x", "y"],
  });
});

test("removing main selects the next carousel asset", () => {
  const result = removeAsset(base, "carousel", "a");
  assert.equal(result.manifest.main_asset_id, "b");
  assert.deepEqual(result.manifest.carousel_asset_ids, ["b", "c"]);
  assert.deepEqual(restoreRemovedAsset(result.manifest, result.undo), base);
});

test("removing all details preserves an explicit empty list", () => {
  const result = removeAsset(base, "detail", "d");
  assert.deepEqual(result.manifest.detail_asset_ids, []);
});

test("reorder keeps first carousel as main and select-main moves to index zero", () => {
  const moved = moveAsset(base, "carousel", "c", -1);
  assert.deepEqual(moved.carousel_asset_ids, ["a", "c", "b"]);
  assert.equal(moved.main_asset_id, "a");
  const selected = selectMainAsset(base, "c");
  assert.equal(selected.main_asset_id, "c");
  assert.deepEqual(selected.carousel_asset_ids, ["c", "a", "b"]);
});

test("selecting an asset outside carousel moves it to position one", () => {
  const selected = selectMainAsset(base, "x");
  assert.equal(selected.main_asset_id, "x");
  assert.deepEqual(selected.carousel_asset_ids, ["x", "a", "b", "c"]);
  assert.deepEqual(selectMainAsset(selected, "x").carousel_asset_ids, selected.carousel_asset_ids);
});

test("new main is prepended to carousel exactly once", () => {
  const added = addAssets(base, "main", ["x"]);
  assert.equal(added.main_asset_id, "x");
  assert.deepEqual(added.carousel_asset_ids, ["x", "a", "b", "c"]);
  assert.deepEqual(addAssets(added, "main", ["x"]).carousel_asset_ids, added.carousel_asset_ids);
});

test("multi-file additions deduplicate and preserve order", () => {
  const withLegacyDuplicate = { ...base, carousel_asset_ids: ["a", "b", "a"] };
  assert.deepEqual(
    addAssets(withLegacyDuplicate, "carousel", ["x", "x", "b", "y"]).carousel_asset_ids,
    ["a", "b", "x", "y"],
  );
});

test("deleting the final carousel image leaves a visible no-main state", () => {
  const result = removeAsset(
    { main_asset_id: "a", carousel_asset_ids: ["a"], detail_asset_ids: [], library_asset_ids: [], semantic_asset_ids: {} },
    "carousel",
    "a",
  );
  assert.equal(result.manifest.main_asset_id, "");
  assert.deepEqual(result.manifest.carousel_asset_ids, []);
});

test("setting main moves it to carousel position one", () => {
  const next = selectMainAsset(base, "b");
  assert.deepEqual(next.carousel_asset_ids, ["b", "a", "c"]);
  assert.equal(next.main_asset_id, "b");
});

test("preview cards ask the local media endpoint for a thumbnail", () => {
  const asset = {
    id: "a",
    origin: "source" as const,
    preview_url: "/api/product-processing/media-assets/abc/content?expires=1&signature=x",
    public_url: "https://cdn.example.com/a.jpg",
    publication_status: "local" as const,
    width: 800,
    height: 800,
    bucket: "source" as const,
    source_kind: "main" as const,
    sku_id: "",
    media_asset_id: "abc",
    media_status: "ready" as const,
    text_review_status: "" as const,
    text_review_reason: "",
  };
  assert.equal(assetThumbUrl(asset), `${asset.preview_url}&w=320`);
  // 放大预览必须回到原图，不能拿缩略图。
  assert.equal(assetFullUrl(asset), asset.preview_url);
  // COS / 静态图床没有缩略图能力，直接用原图。
  assert.equal(
    assetThumbUrl({ ...asset, preview_url: "https://cdn.example.com/a.jpg" }),
    "https://cdn.example.com/a.jpg",
  );
});

test("moving carousel changes main with the first card", () => {
  const next = moveAsset(base, "carousel", "b", -1);
  assert.equal(next.main_asset_id, "b");
});

test("promote and remove library membership", () => {
  const promoted = promoteToLibrary(base, "source-1");
  assert.deepEqual(promoted.library_asset_ids, ["source-1"]);
  const removed = removeFromLibrary(promoted, "source-1");
  assert.deepEqual(removed.library_asset_ids, []);
});

const qcAsset = (id: string, accepted = false, failed = true): PreviewImageAsset => ({
  id,
  origin: "generated",
  preview_url: "",
  public_url: null,
  publication_status: "ready",
  width: 800,
  height: 800,
  bucket: "processed",
  source_kind: "",
  sku_id: "",
  media_asset_id: id,
  media_status: "ready",
  text_review_status: failed ? "qc_failed" : "clear",
  text_review_reason: failed ? "质检未通过" : "",
  qc_user_accepted: accepted,
});

test("QC acceptance uses saved asset projections and only current export identities", () => {
  const assets = [qcAsset("a", true), qcAsset("d", true), qcAsset("library", true), qcAsset("b", true, false)];
  assert.deepEqual(collectQcAcceptedAssetIds(assets, { ...base, library_asset_ids: ["library"] }), ["a", "d"]);
  assert.deepEqual(collectQcAcceptedAssetIds(assets, base, ["d", "a", "a", "b", "library", "foreign"]), ["a", "d"]);
  assert.deepEqual(collectQcAcceptedAssetIds(assets, base, []), [], "显式撤销不可回退成已保存的确认");
});

test("QC acceptance toggles one selected image without changing QC or manifest", () => {
  const assets = [qcAsset("a"), qcAsset("d"), qcAsset("library"), qcAsset("b", false, false)];
  const before = structuredClone({ assets, manifest: base });
  const accepted = toggleQcAcceptance(assets, base, ["d"], "a");
  assert.deepEqual(accepted, ["a", "d"]);
  assert.deepEqual(toggleQcAcceptance(assets, base, accepted, "a"), ["d"]);
  assert.deepEqual(toggleQcAcceptance(assets, base, accepted, "library"), accepted);
  assert.deepEqual(toggleQcAcceptance(assets, base, accepted, "b"), accepted);
  assert.deepEqual({ assets, manifest: base }, before);
});

test("removing a QC-failed image from all export lists omits its acceptance", () => {
  const assets = [qcAsset("a", true), qcAsset("d", true)];
  const removed = removeAsset(base, "carousel", "a").manifest;
  assert.deepEqual(collectQcAcceptedAssetIds(assets, removed, ["a", "d"]), ["d"]);
  assert.deepEqual(collectQcAcceptedAssetIds(assets, { ...base, carousel_asset_ids: ["a", "d"] }), ["a", "d"]);
});
