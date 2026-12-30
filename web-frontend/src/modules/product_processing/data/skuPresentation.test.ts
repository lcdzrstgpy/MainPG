import assert from "node:assert/strict";
import test from "node:test";

import { resolveSkuExportImage, variantPresentation } from "./skuPresentation.ts";

test("featured auto keeps the SKU's own image or leaves it blank; explicit modes stay explicit", () => {
  const main = "https://img.example.com/main.jpg";
  const source = "https://img.example.com/red.jpg";
  const manual = "https://img.example.com/manual.jpg";
  const withSource = { sourceImage: source, overrideUrl: "" };
  const missing = { sourceImage: "", overrideUrl: "" };
  assert.deepEqual(resolveSkuExportImage("auto", withSource, main, null, true), { url: source, kind: "source" });
  assert.deepEqual(resolveSkuExportImage("auto", missing, main, null, true), { url: "", kind: "source" });
  assert.deepEqual(resolveSkuExportImage("auto", { ...missing, overrideUrl: manual }, main, null, true), { url: manual, kind: "manual" });
  assert.deepEqual(resolveSkuExportImage("main", withSource, main, null, true), { url: main, kind: "main" });
  assert.deepEqual(resolveSkuExportImage("source", withSource, main, null, true), { url: source, kind: "source" });
  assert.deepEqual(resolveSkuExportImage("auto", missing, main, null, false), { url: main, kind: "main" });
});

test("presents a multi-dimensional SKU with its captured image and separate attributes", () => {
  assert.deepEqual(variantPresentation({
    sku_id: "sofa-gray-double",
    attributes: { "颜色": "灰色", "尺码": "双人沙发 90*160cm" },
    image_url: "https://img.kwcdn.com/product/fancy/sofa-gray.jpg",
    source_price: 17.44,
    source_currency: "USD"
  }), {
    label: "灰色/双人沙发 90*160cm",
    imageUrl: "https://img.kwcdn.com/product/fancy/sofa-gray.jpg",
    priceLabel: "$17.44",
    attributes: [
      { name: "颜色", value: "灰色" },
      { name: "尺码", value: "双人沙发 90*160cm" }
    ]
  });
});

test("rejects unsafe SKU image schemes while preserving the attribute label", () => {
  assert.deepEqual(variantPresentation({
    attributes: { "颜色": "米白" },
    image_url: "javascript:alert(1)"
  }), {
    label: "米白",
    imageUrl: "",
    priceLabel: "-",
    attributes: [{ name: "颜色", value: "米白" }]
  });
});

test("uses the product main image for an old text-only SKU without its own image", () => {
  assert.equal(
    variantPresentation(
      { attributes: { "尺码": "双人沙发 90*160cm" } },
      '',
      'https://img.kwcdn.com/product/fancy/sofa-main.jpg',
    ).imageUrl,
    'https://img.kwcdn.com/product/fancy/sofa-main.jpg',
  );
});

test("uses the yuan symbol only for an actual CNY variant price", () => {
  assert.equal(variantPresentation({ price_cny: 19.59 }).priceLabel, "¥19.59");
  assert.equal(variantPresentation({ source_price: 10.49, source_currency: "CAD" }).priceLabel, "CA$10.49");
  assert.equal(variantPresentation({ price_cny: 17.44 }, "USD").priceLabel, "$17.44");
});

// 采集下来的 SKU 图带 CDN 缩图管道（imageMogr2 thumbnail/50x9999 实测只有 50px），
// 展示层必须提升为原图，否则抽屉/列表里全是糊图，而原图本身是清晰的。
test("upgrades Temu CDN thumbnail query to the original SKU image", () => {
  assert.equal(
    variantPresentation({
      attributes: { "颜色": "米色" },
      image_url: "https://img.kwcdn.com/product/fancy/a772fc5a-5305.jpg?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E",
    }).imageUrl,
    "https://img.kwcdn.com/product/fancy/a772fc5a-5305.jpg",
  );
  assert.equal(
    variantPresentation(
      { attributes: { "颜色": "米色" } },
      "",
      "https://img.kwcdn.com/product/fancy/main.jpg?imageMogr2/format/avif/quality/50/thumbnail/150x9999%3E",
    ).imageUrl,
    "https://img.kwcdn.com/product/fancy/main.jpg",
  );
});

test("keeps signed image URLs and rewrites kwcdn imageView2 to a usable size", () => {
  const signed = "https://img.kwcdn.com/product/a.jpg?x-oss-process=image/resize&Expires=1&Signature=ab";
  assert.equal(variantPresentation({ image_url: signed }).imageUrl, signed);
  assert.equal(
    variantPresentation({ image_url: "https://img.kwcdn.com/product/a.jpg?imageView2/2/w/180/q/70" }).imageUrl,
    "https://img.kwcdn.com/product/a.jpg?imageView2/2/w/1200/q/90",
  );
});
