/**
 * 精选处理守卫：独立页面（不与 AI 处理共用 DOM/视觉），
 * 取数必须带 workspace 头（否则后端落 "local" 空间查不到草稿——2026-11-23 踩过）。
 */
import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

test("listProductDrafts 带 X-Workspace-ID 头", () => {
  const source = readFileSync(new URL("../api/productProcessingApi.ts", import.meta.url), "utf8");
  assert.match(source, /X-Workspace-ID/);
  assert.match(source, /productProcessingApiContext\(\)/);
});

test("精选处理是独立界面（画廊 + 粘性面板），不复用 AI 处理页", () => {
  const shell = readFileSync(new URL("../../../app/layout/WorkspaceShell.tsx", import.meta.url), "utf8");
  assert.match(shell, /case "product_processing_marketing":/);
  assert.match(shell, /<ProductMarketingPage[\s\S]{0,160}onOpenTask/);
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /pm-page/);
  assert.match(page, /商品画廊/);
  assert.match(page, /marketing_templates/);
  assert.match(page, /精选版式（选 1–4 个，另自动产出纯白底主图；主图含多件时逐件各一张）/);
  assert.match(page, /headline_hero/);
  assert.match(page, /infographic_details/);
  // 草稿池口径必须与 AI 处理一致：待处理池（view=summary + 排除 processed/processing/deleted）
  assert.match(page, /view=summary&limit=500/);
  assert.match(page, /pagination\?\.has_more/);
  assert.match(page, /offset \+= data\.pagination\.returned/);
  assert.match(page, /draft.status !== 'processed'/);
});

test("AI 处理页不再带精选专属分支", () => {
  const verify = readFileSync(new URL("./ProductProcessingVerifyPage.tsx", import.meta.url), "utf8");
  assert.ok(!verify.includes("is-marketing"));
  assert.ok(!verify.includes("开始精选处理"));
  assert.match(verify, /产品处理草稿池/);
});

test("精选版式收敛到 4 个（功能细节卡与编号标注合并）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  for (const key of [
    "action_proof",
    "side_rail",
    "use_cases",
    "feature_strip",
    "material_strip",
    // 与细节标注同族（照片+底带）的短词卡版式
    "icon_grid",
    "callout_ring",
  ]) {
    assert.ok(!page.includes(key), `${key} 应已下架`);
  }
  for (const key of [
    "infographic_hero",
    "infographic_details",
    "headline_hero",
    "feature_cards",
    "material_macro",
  ]) {
    assert.ok(page.includes(key), `${key} 应保留`);
  }
  assert.match(page, /细节标注/);
  assert.match(page, /label: '材质工艺'/);
  assert.ok(!page.includes("callout_ring"), "编号标注应并入细节标注，不能单独出现");
  // AI 处理页的精选版式与默认值必须同步，不能还能选到已下架版式
  const task = readFileSync(new URL("./ProductProcessingTaskPage.tsx", import.meta.url), "utf8");
  assert.ok(!task.includes("'action_proof'"));
  assert.ok(!task.includes("'material_strip'"));
  assert.ok(!task.includes("'icon_grid'"));
  assert.ok(task.includes("['infographic_hero', 'infographic_details', 'headline_hero']"));
  for (const [key, label] of [
    ["infographic_hero", "卖点焦点"],
    ["infographic_details", "真实使用"],
    ["headline_hero", "影棚主视觉"],
    ["feature_cards", "细节标注"],
    ["material_macro", "材质工艺"],
  ]) {
    assert.ok(page.includes(`key: '${key}', label: '${label}'`));
    assert.ok(task.includes(`['${key}', '${label}']`));
  }
  assert.ok(task.includes("current.length >= 4"), "单件可选择第 4 个可选版式");
});

test("精选版式说明与标题、场景说明和材质证据数量一致", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /key: 'infographic_details'.*hint: '满幅真实使用照片，配简短标题和一句场景说明'/);
  assert.match(page, /key: 'material_macro'.*hint: '以原图真实材质证据为参考，AI 生成微距质感主图并配 1–3 个材质工艺标签；无可靠纹理时不出图'/);
});

test("套装专属版式只在套装模式提供（6 个各司其职）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /const SET_TEMPLATES/);
  // 套装买家的每个问题各一个版式：场景实拍/全家福/清单/件卡/组合价值/协同流程
  for (const key of ["set_scene", "set_family", "set_lineup", "set_cards", "set_value", "set_flow"]) {
    assert.ok(page.includes(`'${key}'`), `${key} 应在套装清单`);
  }
  // 套装清单不再混单件版式（大字卖点/卖点场景已撤下）
  const setBlock = page.slice(page.indexOf("const SET_TEMPLATES"), page.indexOf("const TEMPLATE_KEYS"));
  assert.ok(!setBlock.includes("'headline_hero'"));
  assert.ok(!setBlock.includes("'infographic_hero'"));
  // 场景实拍默认入选（真实场景是套装最重要的一张）
  assert.match(page, /DEFAULT_SET_TEMPLATES: TemplateKey\[\] = \['set_scene'/);
  // 套装最多 6 个、单件最多 4 个；切模式时超出的残留版式要被清掉
  assert.match(page, /templateLimitForMode\(mode\)/);
  assert.match(page, /return mode === 'set' \? 6 : 4;/);
  // 选卡按 mode 分流；保存的方案按当前模式过滤（套装版式不漏进单件）
  assert.match(page, /templatesForMode\(mode\)\.map/);
  assert.match(page, /sanitizeScheme\(item, SCHEME_KEYS\[index\], mode\)/);
});

test("精选选品支持多方案与批次筛选（一个方案一个任务）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  // 方案配置持久化（只存配置，不存商品选择）
  assert.match(page, /pp\.marketing\.schemes\.v1/);
  assert.match(page, /loadSchemes/);
  // 列表效率：批次筛选走服务端 selection_run_id，批次列表复用 draft-batches
  assert.match(page, /draft-batches\?limit=200/);
  assert.match(page, /selection_run_id=\$\{encodeURIComponent/);
  assert.match(page, /全选筛选结果/);
  // 一方案一任务：按方案逐个提交，各自带独立幂等键
  assert.match(page, /for \(const entry of entries\)/);
  assert.match(page, /marketing_templates: entry\.scheme\.templates/);
  assert.match(page, /'Idempotency-Key':/);
});

test("精选处理所有方案合计最多 50 个商品，选择和提交均有守卫", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /const MAX_MARKETING_PRODUCTS = 50;/);
  assert.match(page, /!assignments\[id\] && totalSelected >= MAX_MARKETING_PRODUCTS/);
  assert.match(page, /next\[id\] \|\| Object\.keys\(next\)\.length < MAX_MARKETING_PRODUCTS/);
  assert.match(page, /const remaining = Math\.max\(0, MAX_MARKETING_PRODUCTS - totalSelected\)/);
  assert.match(page, /candidates\.slice\(0, remaining\)/);
  assert.match(page, /const selectedCount = entries\.reduce\(/);
  assert.ok(page.indexOf('if (selectedCount > MAX_MARKETING_PRODUCTS)') < page.indexOf('for (const entry of entries)'));
  assert.match(page, /disabled=\{!totalSelected \|\| totalSelected > MAX_MARKETING_PRODUCTS \|\| submitting\}/);
  assert.match(page, /已选 \/ 上限/);
  assert.match(page, /所有方案合计/);
  assert.ok(!page.includes('addable.length > 100'));
});

test("精选处理默认多角度出图（朝向不再让用户二选一）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  // 多角度是默认能力：界面上不再出现「统一正向」开关，也不随方案提交开关字段。
  assert.ok(!page.includes("统一正向"));
  assert.ok(!page.includes("poseVariety"));
  assert.ok(!page.includes("marketing_pose_variety"));
});

test("精选处理用共通模板替代注意点（每方案独立，默认自动）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  // 注意点输入框已下架，提交不再带 batch_image_prompt
  assert.ok(!page.includes("注意点"));
  assert.ok(!page.includes("batch_image_prompt"));
  // 共通模板：默认 auto，按方案提交；工具也可以选亮色
  assert.match(page, /styleTemplate: 'auto'/);
  assert.match(page, /marketing_style_template: entry\.scheme\.styleTemplate/);
  assert.match(page, /明亮影棚/);
  assert.match(page, /暗色质感/);
  assert.match(page, /纯白极简/);
  assert.match(page, /生活场景/);
});

test("精选处理用「重要信息」替代产出说明（每方案独立，提交给生成参考）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  // 旧的「方案 X 每商品产出 N 张图片」说明块已整个删除
  assert.ok(!page.includes("每商品产出"));
  assert.ok(!page.includes("pm-output"));
  // 新的选填输入框：每方案一份、限长 300、随提交下发
  assert.match(page, /重要信息（选填）/);
  assert.match(page, /keyInfo: string/);
  assert.match(page, /maxLength=\{300\}/);
  assert.match(page, /marketing_key_info: entry\.scheme\.keyInfo\.trim\(\)/);
  assert.match(page, /keyInfo: typeof value\.keyInfo === 'string'/);
});

test("套装精选入口暂时隐藏，单件精选与套装能力保留", () => {
  // 2026-12-02 用户要求：先专心做单品精选，侧栏不再暴露套装入口；
  // 页面组件与后端套装链路保留，恢复时把入口加回 modules.ts 即可。
  const shell = readFileSync(new URL("../../../app/layout/WorkspaceShell.tsx", import.meta.url), "utf8");
  const modules = readFileSync(new URL("../../../app/navigation/modules.ts", import.meta.url), "utf8");
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /mode\?: 'single' \| 'set'/);
  assert.match(page, /marketing_mode: mode/);
  assert.ok(!modules.includes("marketingSetStart"));
  assert.ok(!modules.includes('label: "套装精选"'));
  // 路由与组件能力保留，避免以后恢复入口时重写页面
  assert.match(shell, /case "product_processing_marketing_set":/);
  assert.match(shell, /mode="single"/);
  assert.match(shell, /mode="set"/);
});

test("单件精选支持管理 SKU（改名/删除/恢复/批量删除，保存回草稿）", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /MarketingSkuDrawer/);
  assert.match(page, /管理 SKU/);
  assert.match(page, /pm-card-wrap/);
  assert.match(page, /draftSkuCount/);
  assert.match(page, /source_variant_records/);

  const drawer = readFileSync(
    new URL("../components/MarketingSkuDrawer.tsx", import.meta.url),
    "utf8",
  );
  // 与 AI 处理草稿池同口径：组合名可改、可删除/恢复、按序号批量删除
  assert.match(drawer, /sku_name_edits/);
  assert.match(drawer, /sku_name_deletes/);
  assert.match(drawer, /method: 'PATCH'/);
  assert.match(drawer, /删除该范围/);
  assert.match(drawer, /不会进入本次精选处理/);
  assert.match(drawer, /Array\.isArray\(raw\.source_variant_records_all\)/);
  assert.match(drawer, /source_variant_records_all\?: DraftVariant\[\]/);
  assert.match(drawer, /每个商品至少保留 1 个 SKU/);
  // 卡片/开工计数仍使用 active，不能将管理恢复基准用于处理计数。
  assert.doesNotMatch(page, /source_variant_records_all/);
});

test("单件精选卡片提供可点击的原链接", () => {
  const page = readFileSync(new URL("./ProductMarketingPage.tsx", import.meta.url), "utf8");
  assert.match(page, /原链接/);
  assert.match(page, /draftSourceUrl/);
  assert.match(page, /product_link/);
  assert.match(page, /target="_blank"/);
  assert.match(page, /rel="noreferrer noopener"/);
  // 只放行 http(s)，避免把 javascript: 之类地址渲染成可点链接
  assert.match(page, /parsed\.protocol === 'http:'/);
});
