from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..domain.models import MAX_MARKETING_PRODUCTS, DailySelectionHandoffEnvelope, DailySelectionRun, SiteCode, TargetLanguage

PROCESSING_SCOPE_OPTIONS = {
    "title": "标题",
    "details": "详情",
    "product_dimensions": "产品尺寸",
    "four_grid": "智能生图",
    "detail_images": "详情图",
    "marketing_images": "精选处理",
    "sku_images": "SKU 图",
    "qualification": "资质",
}


class DraftCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    source_type: str = "manual"
    source_ref: str = ""
    candidate_id: str | None = None
    skc: str | None = None
    sku: str | None = None
    product_name: str = ""
    title: str = ""
    description: str = ""
    image_url: str = ""
    main_image_url: str = ""
    cost: float | None = None
    declared_price: float | None = None


class DraftUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    source_ref: str | None = None
    skc: str | None = None
    sku: str | None = None
    product_name: str | None = None
    title: str | None = None
    description: str | None = None
    image_url: str | None = None
    main_image_url: str | None = None
    image_path: str | None = None
    cost: float | None = None
    declared_price: float | None = None
    status: str | None = None
    # 手动精小品标注：''=自动识别，precision=强制精小品，standard=强制普通。
    precision_annotation: str | None = None
    sku_name_edits: dict[str, str] | None = None
    sku_name_deletes: list[str] | None = None


class ComboSourceAddRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    source_type: str = "draft_pool"
    draft_id: int | None = None
    title: str = ""
    url: str = ""


class MarketingGenerateRequest(BaseModel):
    """精选处理独立生成：一个草稿、一个版式、一张营销图。"""

    draft_id: int
    template: str = Field(default="headline_hero", description="版式：headline_hero / action_proof")
    # 出图模式：single=单件（默认，行为与旧版一致）；set=套装（多件套：强制数件数、
    # 本地合成 hero 保件数、择优/终检加件数判据）。
    mode: Literal["single", "set"] = "single"
    marketing_style_template: Literal["auto", "bright", "dark", "white", "lifestyle"] = "auto"


class ComboProcessRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    draft_id: int
    prompt: str = ""


class DraftDeleteRequest(BaseModel):
    draft_ids: list[int] = Field(default_factory=list)
    delete_all: bool = False

    @field_validator("draft_ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(item for item in value if item > 0))


class DraftRestoreRequest(BaseModel):
    draft_ids: list[int] = Field(default_factory=list)

    @field_validator("draft_ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(item for item in value if item > 0))


class DraftDirectPublishRequest(BaseModel):
    """草稿池「直接上架」：勾选的草稿标记为直链采集，直接进成品库。"""

    draft_ids: list[int] = Field(default_factory=list)

    @field_validator("draft_ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(item for item in value if item > 0))


class DraftSkuAvailabilityRequest(BaseModel):
    draft_ids: list[int] = Field(default_factory=list)
    # 强制检测：忽略「SKU 规格图 ≥ 20 张即跳过」的性能阈值，把大图集链接也检一遍。
    force: bool = False
    # 只判尺寸、跳过中文 OCR：1:1 判定读的是库里已存的宽高元数据（零成本），
    # 中文检测要逐张跑 OCR（实测约 277ms/张，4 并发下 1400 张要 ~98 秒）。
    # 勾选后跳过 OCR，按「尺寸口径可用」落库（严格模式下仍会拦住非 1:1 / 偏小，
    # 保住店小秘整单拒收这条硬合规）。
    skip_text_check: bool = False
    # 严格使用原 SKU 原图：默认 False（宽松）。宽松模式下非 1:1 / 最小边 < 800 的规格原图
    # 不判死，导出时物理规范化到 800×800 后仍用原图；严格模式下仅「本身 1:1、≥800 且无中文」
    # 才用原图，否则回退商品主图。
    strict_sku_source: bool = False

    @field_validator("draft_ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(item for item in value if item > 0))


class DraftProcessRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str = "产品处理任务-草稿池商品"
    draft_ids: list[int]
    max_products: int = Field(default=0, ge=0, le=1000)
    async_mode: bool = True
    preflight_only: bool = False
    category_preflight_only: bool = False
    force_new_task: bool = False
    plugin_session_id: int | None = None
    # 精品模式：勾选草稿走「1 张 4K 四宫格、本地拆成 4 张高清图」流程，其余逻辑一致
    premium_draft_ids: list[int] = []
    # 强制入库：用户对失败/待确认草稿点击「我已知晓，仍要入库」后重新提交时带上。
    # 图片质量门不再阻断（回退来源图继续走完流水线），预检环节可人工修正信息。
    force_import_draft_ids: list[int] = []
    # SKU 原图可用性分类（处理设置页检测结果）：{draft_id: "source"|"main"|"auto"}。
    # source=该链接每个 SKU 用规格原图；main=统一用商品主图（中文水印/无规格图/规格图过多）；
    # auto=规格图还没同步完、此刻无法定论，显式回落默认策略，待素材同步完成后由后端自动补判。
    # 处理时写入草稿预检覆盖，导出最终版表格按此分流；用户仍可在预检页修改。
    variant_image_classification: dict[int, Literal["source", "main", "auto", "ai"]] = {}
    # 「优化链接 SKU」勾选结果：{draft_id: [variant_key, ...]}，命中的来源变种导出时整行剔除。
    # 处理时并入草稿预检覆盖的 excluded_variant_keys（与用户手工排除取并集）。
    variant_image_exclusions: dict[int, list[str]] = {}
    # 「严格使用原 SKU 原图」开关：False（默认，宽松）时非 1:1 / 最小边 < 800 的规格原图
    # 导出时物理规范化到 800×800 后仍用原图；True 时仅本身合格的原图才用，否则回退主图。
    # 处理时写入草稿预检覆盖，导出最终版表格按此分流。
    strict_sku_source: bool = False
    # 旧版布尔开关（向后兼容）
    title_optimize: bool = True
    description: bool = True
    size: bool = True
    grid_image: bool = True
    detail_image: bool = True
    # 精选处理：AI 出照片层 + 本地排版合成营销图，产出追加进轮播图。默认关。
    marketing_images: bool = False
    # 精选版式（marketing_images=True 时生效）：从版式库选 3 个左右；
    # 可选 headline_hero / action_proof / icon_grid / material_strip / use_cases。
    marketing_templates: list[str] = Field(default_factory=list)
    # 精选图生图档位：highest=Seedream Pro（默认，质量优先）；standard=Seedream Flash。
    marketing_image_tier: str = "highest"
    # 多角度出图：默认开。各输出位轮换商品摆放朝向，避免一批图全是同一个姿势；
    # 关闭后所有版式统一正向，行为回到旧版。白底主图始终正向，不受此开关影响。
    marketing_pose_variety: bool = True
    # 共通模板：auto=按品类默认；bright=明亮影棚；dark=暗色质感；white=纯白极简；
    # lifestyle=生活场景。选定后不再按品类写死亮暗（工具也能选亮色）。
    marketing_style_template: str = "auto"
    # 用户填写的「重要信息」（选填）：卖点进英文文案，场景/氛围影响生图；
    # 原文绝不画进图片（照片层不拼这段文字）。
    marketing_key_info: str = ""
    # 精选出图模式：single=单件（默认，行为与旧版一致，含标题线索自动检测）；
    # set=套装（多件套：强制数件数、本地合成 hero 保件数、择优/终检加件数判据）。
    marketing_mode: Literal["single", "set"] = "single"
    product_video_template: bool = False
    cos_upload: bool = True
    strict_external: bool = False
    skip_duplicates: bool = False
    ip_check: bool = True
    # 是否自动烧制第 4 格尺寸图（尺寸卡）：默认开启。部分商品不需要尺寸图，
    # 关闭后整批不导入尺寸画布、不烧卡，也不做原链接尺寸图 OCR 预取。
    dimension_card: bool = True
    # 场景风格：决定四格背景族（ornate 花哨（默认） / lifestyle 生活 / minimal 极简 / smart 智能混合）。
    scene_style: str = "ornate"
    # 主图背景：scene=主图也用场景背景（默认，客户反馈纯白单调）；white=主图保持纯白。
    main_background: str = "scene"
    # 主图是否用白底商品图：默认 False（主图用拼接场景图），True 时轮播首图换成白底图。
    white_main: bool = False
    # 设计师模式：底图生成后，本地把这 4 张底图下游派生成电商设计图（S1 大字报 / S2 画框卡 /
    # S5 卖点条，1:1、全英文），追加进轮播图。默认关闭；开启时额外消耗 1 次 LLM 文案。
    designer_mode: bool = False
    # 麻将专业模式：AI 只出空白牌，牌面字/花纹由本地图案库扣取后回贴（不重画图案）。
    mahjong_mode: bool = False
    # 麻将出图方式：ai=AI 生图（默认）；3d=本地 Blender 建模渲染（字纹真实、尺寸一致，但没有台面实景）。
    mahjong_render: str = "ai"
    # 手选系统底板 id（bg_*）；空=按品类自动选背景片段。
    background_template: str = ""
    qualification_mode: bool | str = False
    ai_media_opt_in: bool = True
    image_rewrite: bool = True
    preserve_source_images: bool = True
    source_image_to_library: bool | None = None
    target_site: SiteCode = "US"
    target_language: TargetLanguage = "en"
    # 新版原型风格选项
    processing_scope: list[str] = Field(default_factory=list)
    include_product_video: bool = False
    max_parallel_drafts: int = Field(default=1, ge=1, le=20, description="最大并行处理数，1=串行，上限20")
    image_generation_count: int = Field(
        default=4,
        description="旧客户端兼容字段；当前固定为 4，普通与精品均一次生成智能生图后本地拆分",
    )
    # 「本批次辅助提词（区域辅助出图）」：由前端「提示词预设模板」板块生成/编辑后随请求传入。
    # 非空时作为附加要求注入本批每条的轮播/精品/详情生图提示词（由 _apply_batch_image_guidelines
    # 包裹固定约束声明，绝不覆盖结构/保真逻辑）；为空则不注入，保持系统默认行为。
    batch_image_prompt: str = ""
    # 批次级品类组合覆盖：auto=每个链接按标题自动分类；指定品类 id=整批统一用该品类组合。
    image_category_override: str = "auto"
    # 五层卡片的批次级选择：auto=使用该品类的默认卡；指定卡 id=整批统一。
    image_frame: str = "auto"
    image_light: str = "auto"
    image_tone: str = "auto"
    image_detail: str = "auto"
    # 全局生图风格：auto=按品类默认风格；指定 style id=整批统一风格。
    image_style: str = "auto"
    # 四格逐格卡片：数组顺序对应 panel 1-4；每项可覆盖五层、场景卡与辅助道具卡。
    image_panels: list[dict[str, Any]] = Field(default_factory=list)
    # 小白模板商业意图：hero_proof / lifestyle_use / macro_craft / knolling_set；auto=不附加。
    image_preset: str = "auto"
    # 「一键随机模板」：默认关闭，打开后忽略选定的模板，本批次每条链接稳定随机分配到
    # A/B/C/D 生图模板与 A/B 描述模板（一个批次内混搭多套处理方式）。
    random_template: bool = False

    @field_validator("draft_ids")
    @classmethod
    def require_drafts(cls, value: list[int]) -> list[int]:
        normalized = list(dict.fromkeys(item for item in value if item > 0))
        if not normalized:
            raise ValueError("draft_ids is required")
        return normalized

    @field_validator("processing_scope")
    @classmethod
    def valid_scope(cls, value: list[str]) -> list[str]:
        valid = set(PROCESSING_SCOPE_OPTIONS)
        invalid = set(value) - valid
        if invalid:
            raise ValueError(f"processing_scope 包含非法值: {sorted(invalid)}")
        return list(dict.fromkeys(value))

    @field_validator("image_generation_count")
    @classmethod
    def valid_image_generation_count(cls, value: int) -> int:
        if value not in {1, 2, 4}:
            raise ValueError("image_generation_count 必须是 1、2 或 4")
        return value

    @model_validator(mode="after")
    def sync_scope_and_legacy_options(self) -> "DraftProcessRequest":
        scope = set(self.processing_scope)
        legacy_scope = {
            "title": self.title_optimize,
            "details": self.description,
            "product_dimensions": self.size,
            "four_grid": self.grid_image,
            "detail_images": self.detail_image,
            "marketing_images": self.marketing_images,
            "sku_images": self.image_rewrite,
            "qualification": bool(self.qualification_mode) if isinstance(self.qualification_mode, bool) else True,
        }
        if not scope:
            # 没有传 processing_scope 时，从旧布尔字段推导
            scope = {key for key, enabled in legacy_scope.items() if enabled}
            self.processing_scope = list(scope)
        else:
            # 传了 processing_scope 时，同步旧布尔字段，保持后端现有逻辑可用
            self.title_optimize = "title" in scope
            self.description = "details" in scope
            self.size = "product_dimensions" in scope
            self.grid_image = "four_grid" in scope
            self.detail_image = "detail_images" in scope
            self.marketing_images = "marketing_images" in scope
            self.image_rewrite = "sku_images" in scope
            if isinstance(self.qualification_mode, bool):
                self.qualification_mode = "strict" if (self.qualification_mode and "qualification" in scope) else "standard"
            elif "qualification" not in scope:
                self.qualification_mode = "standard"
            elif self.qualification_mode not in {"standard", "strict"}:
                self.qualification_mode = "standard"
        if self.include_product_video:
            self.product_video_template = True
        if self.marketing_images:
            effective_ids = list(dict.fromkeys(value for value in self.draft_ids if value > 0))
            if self.max_products > 0:
                effective_ids = effective_ids[:self.max_products]
            if len(effective_ids) > MAX_MARKETING_PRODUCTS:
                raise ValueError(f"精选处理每次最多 {MAX_MARKETING_PRODUCTS} 个商品，请分批处理")
        if not self.marketing_images:
            # 没跑营销图时套装模式无意义，归一成 single 防脏数据进 settings。
            self.marketing_mode = "single"
        return self


class RetryTaskRequest(BaseModel):
    plugin_session_id: int | None = None
    draft_ids: list[int] = Field(default_factory=list)


class PreviewImageManifestInput(BaseModel):
    main_asset_id: str = ""
    carousel_asset_ids: list[str] = Field(default_factory=list)
    detail_asset_ids: list[str] = Field(default_factory=list)
    library_asset_ids: list[str] = Field(default_factory=list)
    semantic_asset_ids: dict[str, str] = Field(default_factory=dict)


class ShippingPackageRecordOverride(BaseModel):
    """Manual patch for one already-matched SKU package row."""

    model_config = ConfigDict(extra="forbid")

    length_cm: float | None = None
    width_cm: float | None = None
    height_cm: float | None = None
    volume_cm3: float | None = None
    weight_g: float | None = None

    @field_validator("length_cm", "width_cm", "height_cm", "volume_cm3", "weight_g", mode="before")
    @classmethod
    def _reject_boolean_measurement(cls, value: Any) -> Any:
        # Pydantic would otherwise coerce JSON true/false to 1.0/0.0.
        if isinstance(value, bool):
            raise ValueError("shipping package measurements must not be boolean")
        return value

    @field_validator("length_cm", "width_cm", "height_cm", "volume_cm3", "weight_g")
    @classmethod
    def _positive_finite_measurement(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("shipping package measurements must be finite and greater than zero")
        return value

    @model_validator(mode="after")
    def _requires_a_change(self) -> "ShippingPackageRecordOverride":
        if all(getattr(self, key) is None for key in ("length_cm", "width_cm", "height_cm", "volume_cm3", "weight_g")):
            raise ValueError("shipping package override must contain at least one measurement")
        return self


class PreviewDesiredState(BaseModel):
    title: str
    description: str
    core_fields: dict[str, Any] = Field(default_factory=dict)
    # Keyed by source SKU/variant key. Patches contain only fields manually
    # changed by the operator, while captured rows remain immutable evidence.
    shipping_package_records: dict[str, ShippingPackageRecordOverride] = Field(default_factory=dict)
    image_manifest_v2: PreviewImageManifestInput
    # SKU 规格图导出策略：source=每个 SKU 用采集到的规格原图（缺失回退商品主图）；
    # main=全部 SKU 统一用商品主图替代；auto=按草稿池「SKU 规格图可用性判断」结论自动
    # 选择——判定干净且结论未失效时用规格原图，其余（不可用/未判定）走商品主图。
    # 默认 auto：保证未人工干预时不会把带中文的来源规格图直接导出；判定干净的 SKU
    # 仍逐个用规格原图。source / main / ai 为用户显式选择，优先级永远高于 auto。
    # ai：全部 SKU 规格图用 AI 重新生成（导出写回重绘成品，失败/未生成回退主图）。
    # 仅影响导出时预览图/颜色图列取值。
    variant_image_mode: Literal["source", "main", "auto", "ai"] = "auto"
    # 被操作员整行剔除的 SKU 规格：导出时该变种不产生任何表格行。
    excluded_variant_keys: list[str] = Field(default_factory=list)
    # 逐个 SKU 指定规格图：key=SKU 变种键，值=预览资产 ID 或 http(s) 图片地址。
    variant_image_overrides: dict[str, str] = Field(default_factory=dict)
    qc_user_accepted_asset_ids: list[str] = Field(default_factory=list)


class PreviewAssetImportRequest(BaseModel):
    """把外部图片转存成本商品的预览资产（供前端同源读取像素后裁剪）。"""

    model_config = ConfigDict(extra="forbid")

    draft_id: int
    url: str = Field(min_length=1, max_length=2000)


class PreviewSaveItem(BaseModel):
    product_draft_id: int
    expected_preview_revision: int = Field(ge=0)
    expected_result_version: str = Field(default="", max_length=64)
    overrides: PreviewDesiredState


class PreviewSaveRequest(BaseModel):
    items: list[PreviewSaveItem] = Field(default_factory=list)


class PreviewFinalizeRequest(PreviewSaveRequest):
    # 最终导出模板：dxm=店小秘，apparel=妙手服饰类，general=妙手非服饰类
    export_format: Literal["dxm", "apparel", "general"] = "dxm"


class PreviewExcludeRequest(BaseModel):
    """批量排除/恢复预检商品链接，供「删除所选 / 一键剔除失败链接」使用。"""

    model_config = ConfigDict(extra="forbid")

    draft_ids: list[int] = Field(default_factory=list)
    excluded: bool = True


class PreviewImageRegenItem(BaseModel):
    """单张重做请求：asset_id 为预检图片的资产 id，prompt 为该张的修改提示词。"""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(default="", max_length=600)


class PreviewImageRegenRequest(BaseModel):
    """批量重做：一次提交多张（每张可带自己的提示词）。"""

    model_config = ConfigDict(extra="forbid")

    items: list[PreviewImageRegenItem] = Field(default_factory=list)


class MiaoshouExportRequest(BaseModel):
    """按预检完成记录再次导出妙手导入模板（服饰类 / 非服饰类）。"""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=16)


class ListingAdviceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=2000)
    description: str = Field(default="", max_length=10000)
    category_path: str = Field(default="", max_length=1000)
    request_id: str = Field(min_length=8, max_length=100)


class PromptUpdateRequest(BaseModel):
    prompts: dict[str, str] = Field(default_factory=dict)


class PromptTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    template_id: int | None = None
    name: str = ""
    prompts: dict[str, str] = Field(default_factory=dict)
    activate: bool = True


class BatchImagePromptRequest(BaseModel):
    """「本批次辅助提词」生成请求：按草稿 ids 或直接标题列表生成本批生图辅助提词。"""

    model_config = ConfigDict(extra="allow")

    draft_ids: list[int] = Field(default_factory=list)
    titles: list[str] = Field(default_factory=list)
    target_site: SiteCode = "US"
    target_language: TargetLanguage = "en"
    category: str = ""


class ImagePromptPreviewRequest(BaseModel):
    """五层卡片预览请求：返回组装后的单行提示词与词数。"""

    model_config = ConfigDict(extra="allow")

    category_id: str = "general"
    frame: str = "auto"
    light: str = "auto"
    tone: str = "auto"
    detail: str = "auto"
    style: str = "auto"
    # 四格逐格卡片：每格可覆盖五层、场景卡与辅助道具卡。
    panels: list[dict[str, Any]] = Field(default_factory=list)
    # 小白模板商业意图：hero_proof / lifestyle_use / macro_craft / knolling_set。
    preset_id: str = "auto"


class DailySelectionIntakeRequest(DailySelectionRun):
    pass


class BackgroundUploadRequest(BaseModel):
    """自定义背景上传：前端 FileReader 读成 base64 data URL 后 POST 过来。

    走 JSON 而不是 multipart，避免为此额外依赖 python-multipart 的解析路径；
    上限 15MB 由 domain 层校验，base64 膨胀约 1.33 倍，仍在 FastAPI 默认请求体范围内。
    """

    model_config = ConfigDict(extra="ignore")

    data: str = Field(min_length=1, description="base64 或 data URL")
    name: str = ""


class DailySelectionHandoffRequest(BaseModel):
    handoffs: list[DailySelectionHandoffEnvelope] = Field(min_length=1)


class DownloadRequest(BaseModel):
    task_id: int
    kind: str


def extras(model: BaseModel) -> dict[str, Any]:
    return dict(model.model_extra or {})
