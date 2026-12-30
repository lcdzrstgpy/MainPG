import type { ImageCategoryId, PanelSelection } from '../data/imageCardOptions';

export type DraftStatus = "draft" | "processing" | "processed" | "deleted" | "attention_required";

export type Draft = {
  id: number;
  workspace_id: string;
  source_type: string;
  source_ref: string;
  candidate_id: string | null;
  selection_run_id: string | null;
  // 采集批次展示名（后端按来源渠道回填；老批次或未分组为空串）。
  batch_display_name?: string;
  handoff_id: string | null;
  handoff_idempotency_key: string | null;
  skc: string | null;
  sku: string | null;
  product_name: string;
  title: string;
  description: string;
  image_url: string;
  image_path: string;
  cost: number | null;
  declared_price: number | null;
  status: DraftStatus;
  raw_payload: Record<string, any>;
  media_contract_version: number;
  /** 落库的 SKU 规格图可用性结论（JSON 字符串；空串=从未判定）。 */
  sku_availability_raw?: string;
  /** 手动精小品标注：空串=自动识别，precision=强制精小品，standard=强制普通。 */
  precision_annotation?: string;
  /** 采集到的准确重量标签（如 350g / 1.2kg）；无准确重量时为 null，不显示标签。 */
  weight_label?: string | null;
  created_at: string;
  updated_at: string;
};

export type DraftSummary = Draft & {
  raw_payload_summary?: boolean;
};

export type DraftVariant = {
  sku_id?: string;
  source_sku_id?: string;
  display_name?: string;
  attributes?: Record<string, string>;
  image_url?: string | null;
  imageUrl?: string | null;
  featured_source_image_url?: string | null;
  price_cny?: number | null;
  source_price?: number | null;
  source_currency?: string | null;
  min_order_quantity?: number | null;
  [key: string]: any;
};

export type DraftUpdateRequest = {
  source_ref?: string;
  skc?: string;
  sku?: string;
  product_name?: string;
  title?: string;
  description?: string;
  image_url?: string;
  main_image_url?: string;
  image_path?: string;
  cost?: number;
  declared_price?: number;
  status?: string;
  precision_annotation?: string;
  sku_name_edits?: Record<string, string>;
  sku_name_deletes?: string[];
};

export type TaskItemStatus =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "skipped"
  | "attention_required"
  | "preflight_passed";

export type TaskItem = {
  id: number;
  item_id: number;
  task_id: number;
  product_draft_id: number | null;
  skc: string;
  spu: string;
  title: string;
  image_url: string;
  status: TaskItemStatus;
  reason: string;
  result: Record<string, unknown>;
  created_at: string;
  updated_at: string;
};

export type TaskStatus =
  | "queued"
  | "running"
  | "paused"
  | "cancelled"
  | "completed"
  | "failed"
  | "partial_failure";

export type Task = {
  id: number;
  task_id: number;
  workspace_id: string;
  title: string;
  status: TaskStatus;
  preflight_only: boolean;
  total_count: number;
  success_count: number;
  failed_count: number;
  skipped_count: number;
  settings: Record<string, unknown>;
  idempotency_key: string | null;
  output_file: string;
  error_report_file: string;
  video_manifest_file: string;
  cleared_from_product_processing: boolean;
  created_at: string;
  updated_at: string;
  items: TaskItem[];
};

export type EngineStatus = {
  available: boolean;
  ready: boolean;
  unavailable_reasons: string[];
  app_dir: string;
  app_file: string;
  python: string;
  worker: string;
  message: string;
  diagnostics: {
    config: Record<string, unknown>;
    tenant_ai_capability: Record<string, unknown>;
    capabilities: Record<string, { enabled: boolean; ready: boolean; reason: string }>;
    dependencies: Record<string, boolean>;
    ocr_gate: Record<string, unknown>;
    storage_root: string;
  };
};

export type DraftListResponse = {
  drafts: Draft[];
  pagination: {
    limit: number;
    offset: number;
    returned: number;
    has_more: boolean;
    view: string;
  };
};

export interface ProcessingScopeOption {
  key: string;
  label: string;
}

export interface ProductProcessingOptions {
  targetSite: 'US' | 'CO' | 'EC';
  targetLanguage: 'en' | 'es';
  maxProducts: number;
  processingScope: string[];
  /** 精选处理：AI 照片层 + 本地排版合成营销图（默认关） */
  marketingImages?: boolean;
  /** 精选版式：单件 infographic_hero/infographic_details/headline_hero/feature_cards/material_macro（可选材质证据版式）；套装 set_lineup/set_cards + 共用版式 */
  marketingTemplates?: string[];
  qualificationMode: 'standard' | 'strict';
  includeProductVideo: boolean;
  skipDuplicates: boolean;
  ipCheck: boolean;
  maxParallelDrafts: number;
  /** 生图提示词模板：A=影棚无缝主图，B=人景叙事（防比价），C=静物平铺俯拍，D=环境远景 */
  imageTemplate?: 'A' | 'B' | 'C' | 'D' | 'E';
  /** 场景主图：第 1 格用真实场景（E 默认开启）。 */
  mainImageScene?: boolean;
  /** 小件/需要尺寸对比时，第 2 格放比例参照。 */
  scaleAnchor?: boolean;
  /** 批次级品类组合：auto=每个链接按标题自动分类；指定品类=整批统一用该品类组合。 */
  imageCategoryOverride?: ImageCategoryId;
  /** 生图组合面板模式：小白模式只选最终效果；导演模式逐层调参。 */
  imageMode?: 'simple' | 'pro';
  /** 五层卡片：auto=使用品类默认卡；指定卡 id=整批统一。 */
  imageFrame?: string;
  imageLight?: string;
  imageTone?: string;
  imageDetail?: string;
  /** 全局风格卡：auto=按品类默认；指定 style id=整批统一。 */
  imageStyle?: string;
  /** 四格逐格卡片：数组顺序对应 panel 1-4。 */
  imagePanels?: PanelSelection[];
  /** 小白模板商业意图：hero_proof / lifestyle_use / macro_craft / knolling_set；auto=不附加。 */
  imagePreset?: string;
  /** 「随机模板」：开启后本批次每条链接随机分配一个效果模板（含对应四格卡片），不再统一用所选模板。 */
  randomImagePreset?: boolean;
  /** 五点描述文案模板：A=卖点前置（结果导向），B=场景代入（痛点导向） */
  descriptionTemplate?: 'A' | 'B';
  /** 历史/API 兼容字段；新前端任务固定发送 4，不再向用户暴露。 */
  imageGenerationCount?: 1 | 2 | 4;
  /** 失败项自动补跑：任务收尾把失败链接重新投入处理链路，每条链接最多自动重跑 1 次（系统轮不向用户计费，默认开启） */
  autoRepull?: boolean;
  /** 是否自动烧制第 4 格尺寸图（尺寸卡）：默认关闭；需要尺寸图的品类可在处理设置里显式开启。 */
  dimensionCard?: boolean;
  /** 场景风格：ornate 花哨（默认）/ lifestyle 生活 / minimal 极简 / smart 智能混合。 */
  sceneStyle?: 'smart' | 'minimal' | 'lifestyle' | 'ornate';
  /** 主图背景：scene 主图也用场景背景（默认）/ white 主图保持纯白。 */
  mainBackground?: 'scene' | 'white';
  /** 主图用白底商品图：默认关闭（主图用拼接场景图）；开启后轮播首图换成白底图。 */
  whiteMain?: boolean;
  /** 麻将专业模式：AI 只出空白牌，牌面字/花纹由本地图案库抠取后回贴（不重画图案）。 */
  mahjongMode?: boolean;
  /** 设计师模式：底图生成后本地派生电商设计图（S1 大字报 / S2 画框卡 / S5 卖点条），追加进轮播。 */
  designerMode?: boolean;
  /** 麻将出图方式：ai=AI 生图（默认）；3d=本地 3D 渲染（牌面按标准牌程序生成，尺寸/字纹绝对一致）。 */
  mahjongRender?: 'ai' | '3d';
  /** 手选的系统背景底板 id（bg_*）；空=按品类自动选背景片段。 */
  backgroundTemplate?: string;
  /** 「一键随机模板」：默认关闭；开启后忽略选定的模板，本批次每条链接随机分配生图/描述模板（一个批次内混搭多套处理方式）。 */
  randomTemplate?: boolean;
}

/** 生图提示词模板注册表（对齐后端 IMAGE_TEMPLATES） */
export interface ImageTemplateOption {
  id: 'A' | 'B' | 'C' | 'D';
  name: string;
  description: string;
}

/** 五点描述模板注册表（对齐后端 DESC_TEMPLATES） */
export interface DescriptionTemplateOption {
  id: 'A' | 'B';
  name: string;
  description: string;
}

export type PreviewCoreFields = {
  sku?: string;
  declared_price?: number | string | null;
  suggested_price?: number | string | null;
  stock?: number | string | null;
  category_path?: string;
  category_id?: string;
  length_cm?: number | string | null;
  width_cm?: number | string | null;
  height_cm?: number | string | null;
  weight_g?: number | string | null;
};

/** 1688「商品件重尺」采集行；仅用于 SKU 物流与导出，不是商品本体尺寸。 */
export type ShippingPackageRecord = {
  /** Stable source SKU id, otherwise the normalized specification combination. */
  variant_key: string;
  specification: string;
  length_cm?: number | string | null;
  width_cm?: number | string | null;
  height_cm?: number | string | null;
  volume_cm3?: number | string | null;
  weight_g?: number | string | null;
  match_status?: "matched" | "unmatched" | "ambiguous";
  source?: string;
  source_label?: string;
};

/** 用户在预检中修改的 SKU 件重尺；按 variant_key 覆盖对应采集行。 */
export type ShippingPackageRecordOverride = Pick<
  ShippingPackageRecord,
  "length_cm" | "width_cm" | "height_cm" | "volume_cm3" | "weight_g"
>;

export type PreviewImageOrigin = "source" | "generated" | "dimension" | "upload" | "composite";

export type PreviewImageBucket = "source" | "processed";

export type PreviewSourceKind = "main" | "gallery" | "sku" | "detail" | "";

/** SKU 原图中文复核状态：""=尚未检测，clear=未检出中文，flagged=检出中文待人工处理，
 * text_check_failed=检测流程失败（不影响图片本身可用），
 * qc_failed=AI 质检两次未过但已保留候选，需人工复核（红字提醒）。 */
export type PreviewTextReviewStatus = "" | "clear" | "flagged" | "text_check_failed" | "qc_failed";

export type PreviewImageAsset = {
  id: string;
  origin: PreviewImageOrigin;
  preview_url: string;
  publication_status:
    | "local"
    | "materializing"
    | "ready"
    | "publishing"
    | "published"
    | "publish_failed";
  public_url: string | null;
  width: number;
  height: number;
  bucket: PreviewImageBucket;
  source_kind: PreviewSourceKind;
  /** 仅「原始 SKU」来源资产带值：对应 source_variant_records 里的 sku_id。 */
  sku_id: string;
  media_asset_id: string;
  media_status: MediaAssetStatus | "";
  text_review_status: PreviewTextReviewStatus;
  text_review_reason: string;
  qc_user_accepted?: boolean;
  qc_user_accepted_at?: string;
};

export type PreviewImageManifest = {
  main_asset_id: string;
  carousel_asset_ids: string[];
  detail_asset_ids: string[];
  library_asset_ids: string[];
  semantic_asset_ids: Record<string, string>;
};

/** 可重做的 AI 底图槽位：Hero 首图 / 设计主图 / 设计场景图。 */
export type PreviewImageRegenKind = "cover" | "design_main" | "design_scene";

/** 预检图片重做能力：media_asset_id 与 assets[].media_asset_id 对应。 */
export type PreviewImageRegen = {
  media_asset_id: string;
  kind: PreviewImageRegenKind;
};

export type MediaAssetOrigin =
  | "remote_source"
  | "ai_generated"
  | "local_synthesis"
  | "preview_upload"
  | "dimension_rendered";

export type MediaAssetStatus =
  | "pending"
  | "materializing"
  | "ready"
  | "retryable"
  | "failed";

export type MediaAssetView = {
  id: string;
  origin: MediaAssetOrigin;
  status: MediaAssetStatus;
  content_type: string;
  width: number;
  height: number;
  preview_url: string;
  error_code: string;
  error_message: string;
};

export type MediaBindingView = {
  binding_id: string;
  asset_id: string;
  role: string;
  slot_id: string;
  sku_id: string;
  variant_label: string;
  sort_order: number;
  status: MediaAssetStatus;
  preview_url: string;
  width: number;
  height: number;
  content_type: string;
  error_code: string;
  error_message: string;
};

export type ImageManifestV2 = {
  main_asset_id: string;
  carousel_asset_ids: string[];
  detail_asset_ids: string[];
  semantic_asset_ids: Record<string, string>;
};

export type DraftMediaGroups = {
  main: MediaBindingView[];
  gallery: MediaBindingView[];
  detail: MediaBindingView[];
  sku: MediaBindingView[];
  carousel: MediaBindingView[];
  dimension: MediaBindingView[];
};

export type DraftMediaResponse = {
  contract_version: number;
  draft_id: number;
  groups: DraftMediaGroups & Record<string, MediaBindingView[]>;
};

/** 处理设置页「SKU 规格图可用性判断」单条链接结果。 */
export type DraftSkuAvailabilityItem = {
  draft_id: number;
  /** pending_sync=规格图已注册但还没同步完，此刻不定论，同步完成后后端自动补判。 */
  status: "pending" | "clean" | "unavailable" | "skipped" | "missing" | "pending_sync";
  clean: boolean;
  sku_image_count: number;
  checked: number;
  chinese: string[];
  failed: number;
  reason: string;
  /** 检出中文的 SKU 变种导出键（「优化链接 SKU」据此剔除对应变种）。 */
  chinese_variant_keys?: string[];
  /** 该链接所有有规格图的 SKU 都检出中文：不剔除，回退商品主图以免整条商品消失。 */
  all_sku_chinese?: boolean;
  /** 规格原图不是 1:1 的 SKU 变种导出键（店小秘「变种预览图」列强制方图）。 */
  not_square_variant_keys?: string[];
  /** 导出前需物理规范化到 800×800（非 1:1 或最小边 < 800）的 SKU 变种导出键。 */
  needs_normalize_variant_keys?: string[];
  /** 参与检测图片的内容指纹：导出侧据此判断结论是否仍然对应当前图集。 */
  fingerprint?: string;
  /** 判定范围被兜底放宽（现存变种缺少可用标识），结论不参与 auto 策略。 */
  scope_relaxed?: boolean;
  judged_at?: string;
};

export type DraftSkuAvailabilityResponse = {
  results: DraftSkuAvailabilityItem[];
  summary: { total: number; clean: number; unavailable: number; skipped: number; pending_sync?: number };
};

/** 落库在草稿上的可用性结论（刷新后读回，供前端还原标记）。 */
export type StoredSkuAvailability = {
  status?: "pending" | "clean" | "unavailable" | "skipped" | "missing" | "pending_sync";
  clean?: boolean;
  sku_image_count?: number;
  checked?: number;
  chinese?: string[];
  failed?: number;
  reason?: string;
  /** 有规格原图可用（含「文字位置已知、导出时避让裁剪」的情况）。 */
  usable_source?: boolean;
  /** 检出中文的变种导出键（原逻辑：剔除整变种）。 */
  chinese_variant_keys?: string[];
  /** 带中文文字框、导出时可裁掉文字的变种导出键（预检页据此直接显示裁剪成品）。 */
  text_box_variant_keys?: string[];
  /** 文字框已知但裁不出可用正方形（中文铺满）的变种导出键：导出与预检都改用商品主图。 */
  uncropable_variant_keys?: string[];
  not_square_variant_keys?: string[];
  needs_normalize_variant_keys?: string[];
  all_sku_chinese?: boolean;
  fingerprint?: string;
  scope_relaxed?: boolean;
  judged_at?: string;
};

export type PreviewFinalizeRun = {
  id: string;
  task_id: number;
  status: "queued" | "publishing" | "publish_failed" | "stale" | "completed";
  workbook_format: PreviewExportFormat;
  /** 该次导出已生成过哪些妙手模板（文件留在本机，可直接重新下载，无需再生成）。 */
  miaoshou_generated?: MiaoshouTemplateKind[];
  total_count: number;
  published_count: number;
  failed_count: number;
  saved_items?: Array<{
    product_draft_id: number;
    preview_revision: number;
    result_version: string;
    overrides: PreviewOverrides & {
      qc_user_acceptances?: Array<{ media_asset_id: string; confirmed_at: string }>;
    };
    manifest: PreviewImageManifest;
  }>;
  errors: Array<{
    content_hash?: string;
    asset_id?: string;
    product_draft_id?: number;
    affected_assets?: Array<{ asset_id: string; product_draft_id: number }>;
    code: string;
    message: string;
  }>;
  workbook_ready: boolean;
  file: string;
  row_count: number;
  product_count: number;
  download: string;
  /** 导出发起时间（历史导出列表用它区分是哪一次）。 */
  created_at?: string;
};

/** 妙手导出模板类型：apparel=服饰类，general=非服饰类。 */
export type MiaoshouTemplateKind = "apparel" | "general";

/** 完成预检并导出的模板格式：dxm=店小秘，apparel=妙手服饰类，general=妙手非服饰类。 */
export type PreviewExportFormat = "dxm" | MiaoshouTemplateKind;

export type MiaoshouExportResponse = {
  task_id: number;
  run_id: string;
  kind: MiaoshouTemplateKind;
  file: string;
  row_count: number;
  product_count: number;
  download: string;
};

export type PreviewOverrides = {
  title?: string;
  description?: string;
  main_image?: string;
  carousel_images?: string[];
  detail_images?: string[];
  core_fields?: PreviewCoreFields;
  shipping_package_records?: Record<string, ShippingPackageRecordOverride>;
  /** SKU 规格图导出策略：source=每个 SKU 用规格原图（缺失回退商品主图）；main=全部用商品主图替代；
   * auto=按草稿池「SKU 规格图可用性判断」结论自动选择（判定干净且未失效→规格原图，否则→主图）；
   * ai=全部 SKU 用 AI 重绘成品替代（未生成 / 失败回退商品主图）。 */
  variant_image_mode?: "source" | "main" | "auto" | "ai";
  /** 被整行剔除的 SKU 变种键：导出时该变种不产生任何表格行。 */
  excluded_variant_keys?: string[];
  /** 逐个 SKU 指定的规格图：键=变种键，值=预览资产 ID 或 http(s) 图片地址。 */
  variant_image_overrides?: Record<string, string>;
};

/** 预检页尺寸图状态：已确认 / 预估 / 缺失 / 失败 / 生成中。 */
export type PreviewDimensionImage = {
  task_item_id: number;
  canvas_item_id: string;
  state: "confirmed" | "estimated" | "missing" | "failed" | "pending";
  canvas_state: string;
  /** applied=原链接尺寸图已加工复用；generated=AI 生成图。 */
  source: "applied" | "generated" | "";
  length_cm: number | null;
  width_cm: number | null;
  height_cm: number | null;
  estimated_fields: string[];
};

export type PreviewItem = {
  item_id: number;
  product_draft_id: number | null;
  media_contract_version: number;
  preview_revision: number;
  result_version: string;
  exportable: boolean;
  /** 不可导出的具体原因（缺轮播/缺详情/来源图兜底等），用于预检页直接提示。 */
  export_blockers?: string[];
  excluded: boolean;
  skc: string;
  status: string;
  reason: string;
  title: string;
  /** AI 生图失败回退来源图：未真正产出可用处理后主图/轮播图（导出回退来源图）。 */
  image_ai_failed?: boolean;
  /** 链接级失败：失败/待确认、部分产出或媒体完整性未通过（不可导出、不计费）。 */
  processing_failed?: boolean;
  /** 链接级失败的统一提示话术（后端下发，供预检/结果页直接展示）。 */
  failure_hint?: string;
  /** 图片/素材是否已在本次响应中投影；false 表示翻页时按需拉取。 */
  media_loaded?: boolean;
  description: string;
  source_url?: string;
  source_image_urls: string[];
  carousel_images: string[];
  main_image: string;
  detail_images: string[];
  core_fields: PreviewCoreFields;
  overrides: PreviewOverrides;
  assets: PreviewImageAsset[];
  image_manifest: PreviewImageManifest;
  /** 可重做的 AI 底图槽位（只有这些图能二次生图；细节图/尺寸卡不在其中）。 */
  image_regen?: PreviewImageRegen[];
  /** 采集的 SKU 包装件重尺，未匹配行仅供预检核对，不参与导出。 */
  shipping_package_records?: ShippingPackageRecord[];
  /** 第 4 格尺寸图状态：已确认/预估/缺失/失败，以及是否复用了加工后的原图。 */
  dimension_image?: PreviewDimensionImage | null;
  /** 重量/尺寸字段来源：manual=手动 / source=采集值 / ai=AI 预估 */
  dimension_provenance?: Record<string, string>;
  /** 每个物流字段的置信度：high / medium / low。 */
  dimension_confidence?: Record<string, string>;
  /** 被人工先验硬边界修正过的 AI 字段。 */
  dimension_clamped_fields?: string[];
  /** AI 与常用词库均未翻译成功、当前保留原文的规格值。 */
  variant_translation_review_values?: string[];
  /** 规格翻译来源计数：AI / 内置词库 / 保留原文。 */
  variant_translation_sources?: {
    ai?: number;
    builtin?: number;
    original?: number;
  };
  /** 精选处理：自动模式只使用各 SKU 自己的规格图，不以商品主图兜底。 */
  featured_sku?: boolean;
  /** 采集到的 SKU 变体（含规格图 image_url），供预检侧栏查看与选择规格图策略。 */
  source_variant_records?: DraftVariant[];
  /** 草稿池「SKU 规格图可用性判断」结论摘要。
   * usable_source=true 表示当前（含指纹校验）可用规格原图导出；reason 说明判定来源：
   * clean / unavailable / skipped / missing / pending / never_judged / scope_relaxed / media_unavailable。 */
  sku_availability?: {
    judged: boolean;
    clean: boolean;
    usable_source: boolean;
    reason: string;
    /** 规格原图非 1:1 的 SKU 变种导出键；非空即说明这批链接为何不能直接用规格原图。 */
    not_square_variant_keys?: string[];
    /** 导出前需物理规范化到 800×800（非 1:1 或最小边 < 800）的 SKU 变种导出键。 */
    needs_normalize_variant_keys?: string[];
    /** 带中文文字框、导出时可裁掉文字的变种导出键（预检页据此直接显示裁剪成品）。 */
    text_box_variant_keys?: string[];
    /** 文字框已知但裁不出可用正方形（中文铺满）的变种导出键：导出与预检都改用商品主图。 */
    uncropable_variant_keys?: string[];
    /** 判定所依据的素材指纹：变化后结论失效，同时用于预览图 URL 的缓存刷新。 */
    fingerprint?: string;
  } | null;
  /** 变种网格缺口。店小秘按「属性值一 × 属性值二」的笛卡尔积识别规格商品，
   * 导出行组合数不足会以「SKU quantity and specification product do not match」整单拒收；
   * 后端导出前会自动补齐缺口组合，这里只用于预检页提前提示。 */
  variant_grid?: VariantGridGaps | null;
};

export type VariantGridGaps = {
  /** 属性一/属性二的名称（导出后为 Color / Size 等英文轴名）。 */
  axis1: string;
  axis2: string;
  /** 两轴全组合数（该商品应有的 SKU 行数）。 */
  expected: number;
  /** 当前实际会导出的组合数。 */
  present: number;
  /** 导出时需要自动补齐的组合数。 */
  missing_count: number;
  /** 其中在预检侧被删除的组合数（补齐后库存置 0，避免重新上架）。 */
  excluded_count: number;
  /** 前 3 个缺口示例，形如「蓝色 / XL」。 */
  sample: string[];
};

export type PreviewResponse = {
  task_id: number;
  task: {
    id: number;
    title: string;
    status: string;
    total_count: number;
    success_count: number;
    failed_count: number;
    skipped_count: number;
  };
  item_count: number;
  /** 元数据分页：当前页起始偏移与是否还有下一页。 */
  item_offset?: number;
  has_more?: boolean;
  /** 全量统计（分页时由服务端计算，避免前端只统计已加载页）。 */
  item_summary?: {
    total: number;
    exportable_count: number;
    failed_count: number;
  };
  items: PreviewItem[];
  excluded_draft_ids: number[];
};

/** 懒加载：按草稿批量返回的图片投影（仅覆盖预检渲染所需字段）。 */
export type PreviewMediaPayload = Pick<
  PreviewItem,
  | 'assets'
  | 'image_manifest'
  | 'image_regen'
  | 'preview_revision'
  | 'main_image'
  | 'carousel_images'
  | 'detail_images'
  | 'exportable'
  | 'export_blockers'
  | 'sku_availability'
>;

export type PreviewMediaResponse = {
  items: Record<string, PreviewMediaPayload>;
};

/** 货源页「查看处理后详情」：某草稿最近一次 AI 处理结果，结构与预检单条 item 一致。 */
export type DraftProcessedPreview = {
  draft_id: number;
  processed: boolean;
  task_id: number | null;
  item_id: number | null;
  /** 实际提供结果的草稿 id；按同名回退时与 draft_id 不同。 */
  matched_draft_id: number | null;
  /** 结果来源："self"=本草稿，"title"=同名已处理草稿。 */
  matched_by: "self" | "title" | null;
  item: PreviewItem | null;
};

export type PreviewExportResponse = {
  task_id: number;
  file: string;
  row_count: number;
  product_count: number;
  download: string;
};

export interface TaskArtifact {
  artifact_id: string;
  kind: 'dxm_import_workbook' | 'failure_manifest' | 'product_video_manifest';
  name: string;
  content_type: string;
  path: string;
}

export interface TaskManifestItemCounts {
  total: number;
  succeeded: number;
  failed: number;
  skipped: number;
  not_processed: number;
  attention_required: number;
  auto_recovery_pending: number;
  identity_review_required: number;
  logistics_review_required: number;
  technical_retryable: number;
  configuration_blocked: number;
}

export interface TaskManifest {
  manifest_id: string;
  task_id: number;
  contract_version: string;
  item_counts: TaskManifestItemCounts;
  created_at: string;
}

export interface TaskProjection {
  id: number;
  task_id: number;
  title: string;
  status: TaskStatus;
  total_count: number;
  success_count: number;
  failed_count: number;
  skipped_count: number;
  created_at: string;
  updated_at: string;
  elapsed_seconds?: number;
  metadata: Record<string, any>;
}

export interface TaskOutputsResponse {
  task_id: number;
  total_count: number;
  success_count: number;
  failed_count: number;
  processed_count: number;
  elapsed_seconds?: number;
  not_processed_count: number;
  attention_required_count: number;
  auto_recovery_pending_count: number;
  identity_review_required_count: number;
  logistics_review_required_count: number;
  technical_retryable_count: number;
  configuration_blocked_count: number;
  skipped_count: number;
  /** 失败项自动补跑（后台自动重处理）状态；未触发时为 null */
  auto_repull?: {
    round: number;
    total: number;
    status: 'running' | 'completed' | 'failed';
    message: string;
    updated_at: string;
  } | null;
  output_file: string;
  error_report_file: string;
  video_manifest_file: string;
  target_site: string;
  target_language: string;
  processing_scope: string[];
  qualification_mode: 'standard' | 'strict';
  include_product_video: boolean;
  items: TaskItem[];
  task: TaskProjection;
  outputs: {
    dxm_import: string;
    error_report: string;
    log_file: string;
    product_video_manifest: string;
  };
  manifest: TaskManifest;
  artifacts: TaskArtifact[];
  message: string;
}

export type TaskHistoryItem = {
  task_id: number;
  title: string;
  /** 任务类型：普通 AI 处理 / 精选处理。 */
  kind?: "processing" | "marketing";
  /** 精选出图模式：set=套装；老任务无此字段按单件显示。 */
  marketing_mode?: "single" | "set";
  /** 这批处理来自哪些采集批次（与「采集批次」下拉同一套命名），商品数多的排前面。 */
  batch_names?: string[];
  /** 批次里前几个商品的标题（后端最多给 3 个），用来在悬停时认出处理的是什么。 */
  sample_items?: Array<{ skc: string; title: string }>;
  status: TaskStatus;
  created_at: string;
  updated_at: string;
  elapsed_seconds?: number;
  date: string;
  total_count: number;
  success_count: number;
  failed_count: number;
  skipped_count: number;
  downloadable: {
    dxm: boolean;
    errors: boolean;
    video_manifest: boolean;
  };
  downloadable_count: number;
  has_downloadable_output: boolean;
  cleared_from_product_processing: boolean;
  target_site: string;
  target_language: string;
  target_language_label: string;
  language_contract_version: string;
};

export type TaskHistoryResponse = {
  tasks: TaskHistoryItem[];
  limit: number;
};

export type {
  CanvasItemState,
  DimensionAnnotation,
  DimensionAsset,
  DimensionCanvasBatch,
  DimensionCanvasItem,
  DimensionChangeItem,
  DimensionChangeSet,
  DimensionEligibilityItem,
  DimensionKey,
  DimensionNotification,
  DimensionProvenance,
  DimensionTaskEligibility,
  DimensionUnit,
  DimensionValue,
  EditorState,
  ImportableDimensionTask,
  NormalizedPoint,
  PhysicalDimensions,
  SaveDimensionItemRequest,
  UploadedDimensionAsset,
} from "./dimensionCanvas";
