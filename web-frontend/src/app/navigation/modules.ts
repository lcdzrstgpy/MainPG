import { AI_VIDEO_NAV } from "../../modules/ai_video/nav.ts";

export type WorkspaceModuleId =
  | "dashboard"
  | "daily_selection"
  | "daily_selection_collection"
  | "product_processing"
  | "product_processing_history"
  | "product_processing_sourcing"
  | "product_processing_tasks"
  | "temu_publish"
  | "temu_draft_library"
  | "temu_publish_history"
  | "combo_generate"
  | "combo_prompt_preset"
  | "combo_history"
  | "dimension_canvas"
  | "pod_customization"
  | "pod_semi_customization"
  | "pod_free_customization"
  | "pod_replica"
  | "pod_fission"
  | "ai_video"
  | "profit_activity"
  | "profit_activity_products"
  | "price_verification"
  | "sourcing_ledger"
  | "order_profit_overview"
  | "order_profit_orders"
  | "order_profit_funds"
  | "order_profit_binding"
  | "order_profit_costs"
  | "order_profit_accounts"
  | "order_profit_capture"
  | "order_profit_home"
  | "order_profit_traffic"
  | "order_profit_sales"
  | "order_profit_recon"
  | "order_profit_settlement"
  | "order_profit_records"
  | "order_profit_freight"
  | "order_profit_profit"
  | "personal_center";

export type WorkspaceNavigationGroupId =
  | "ai_image_service"
  | "product_workflow"
  | "combo_workflow"
  | "pod_workflow"
  | "data_insights"
  | "sourcing_workflow"
  | "order_profit"
  | "order_profit_temu_group"
  | "order_profit_freight_group"
  | "order_profit_cost_workflow"
  | "order_profit_profit_workflow"
  | "overseas_listing"
  | "personal_center"
  | "system_settings"
  | "ai_video";

/** 个人中心页面内的二级面板；点击只切换面板，不新开页签。 */
export type PersonalCenterPanelId =
  | "wallet"
  | "usage"
  | "pricing"
  | "preferences"
  | "version"
  | "storage"
  | "migration"
  | "promo"
  | "feedback"
  | "plugin";

export type WorkspaceNavigationPanel = {
  /** 面板标识：个人中心用面板 key，AI 视频用 iframe 内路径。 */
  id: string;
  label: string;
  iconClass?: string;
  /** 字符图标：沿用内嵌页面原横条导航的符号。 */
  icon?: string;
};

export type WorkspaceModule = {
  id: WorkspaceModuleId;
  label: string;
  icon: string;
  iconClass?: string;
  description: string;
  hiddenFromSidebar?: boolean;
  /** 仅 admin/owner 角色可见并可使用（前端隐藏 + 服务端鉴权双向控制）。 */
  adminOnly?: boolean;
};

export type WorkspaceNavigationGroup = {
  id: WorkspaceNavigationGroupId;
  label: string;
  icon: string;
  iconClass?: string;
  description: string;
  defaultChildId: WorkspaceModuleId;
  /** 子项可以继续是分组（如「图像服务 → POD定制 → 全定制」），最多三层。 */
  children: WorkspaceNavigationItem[];
  /** 页面内二级面板（个人中心 / 系统设置）：子导航只切面板，不新开页签。 */
  panels?: WorkspaceNavigationPanel[];
  /** 面板分组展开时默认落到的面板，缺省为第一个面板。 */
  defaultPanelId?: string;
};

export type WorkspaceNavigationItem = WorkspaceModule | WorkspaceNavigationGroup;

export function isWorkspaceNavigationGroup(item: WorkspaceNavigationItem): item is WorkspaceNavigationGroup {
  return "defaultChildId" in item;
}

const dashboard: WorkspaceModule = {
  id: "dashboard",
  label: "工作台",
  icon: "",
  iconClass: "iconfont icon-dashboard",
  description: "任务概览与快捷入口",
};

const collection: WorkspaceModule = {
  id: "daily_selection",
  label: "采集",
  icon: "",
  iconClass: "iconfont icon-compass",
  description: "采集候选商品并确认入池",
};

const productProcessing: WorkspaceModule = {
  id: "product_processing",
  label: "AI处理",
  icon: "",
  iconClass: "iconfont icon-robot",
  description: "管理草稿池、处理设置与任务进度",
};

const dimensionCanvas: WorkspaceModule = {
  id: "dimension_canvas",
  label: "尺寸画布",
  icon: "",
  iconClass: "iconfont icon-column-width",
  description: "精确制作并审核商品尺寸图",
};

const podCustomization: WorkspaceModule = {
  id: "pod_customization",
  label: "全款直出",
  icon: "",
  iconClass: "iconfont icon-appstore",
  description: "批量生成 POD 图片与标题并导出店小秘文件",
};

const podSemiCustomization: WorkspaceModule = {
  id: "pod_semi_customization",
  label: "印花创作",
  icon: "",
  iconClass: "iconfont icon-bg-colors",
  description: "按提示词生成纯图案花色图，按批次打包下载",
};

const podFreeCustomization: WorkspaceModule = {
  id: "pod_free_customization",
  label: "自由创意",
  icon: "",
  iconClass: "iconfont icon-bulb-fill",
  description: "用户自带提示词逐张生图，支持 Seedream Flash / Pro 与店小秘导出",
};

const podFission: WorkspaceModule = {
  id: "pod_fission",
  label: "爆款裂变",
  icon: "",
  iconClass: "iconfont icon-branches",
  description: "上传爆款样图与白底产品图，自动裂变生成同系列多款商品",
};

const podReplica: WorkspaceModule = {
  id: "pod_replica",
  label: "爆款复刻",
  icon: "",
  iconClass: "iconfont icon-fire",
  description: "把一张 POD 样图图案复刻到多个白底产品，逐款填写上架信息并导出",
};

const aiVideo: WorkspaceModule = {
  id: "ai_video",
  label: "AI 视频（实验）",
  icon: "",
  iconClass: "iconfont icon-video",
  description: "通过 ClipForge 生成电商短视频",
};

const productProcessingHistory: WorkspaceModule = {
  id: "product_processing_history",
  label: "历史记录",
  icon: "",
  iconClass: "iconfont icon-reloadtime",
  description: "查看并找回 AI 处理批次",
};

const temuPublish: WorkspaceModule = {
  id: "temu_publish",
  label: "发布商品",
  icon: "",
  iconClass: "iconfont icon-upload",
  description: "选择类目与属性，组装 Temu 商品发布请求体",
};

const temuDraftLibrary: WorkspaceModule = {
  id: "temu_draft_library",
  label: "成品库",
  icon: "",
  iconClass: "iconfont icon-database",
  // 里面放的是 AI 处理完 / POD 定制完的东西 —— 已经做完了，只差没上架；
  // 叫「草稿」会让人以为还没做完，也和 Temu 后台的草稿箱撞名。
  description: "AI 处理与 POD 定制成品，一键带入发布商品",
};

const temuPublishHistory: WorkspaceModule = {
  id: "temu_publish_history",
  label: "发布历史",
  icon: "",
  iconClass: "iconfont icon-reloadtime",
  description: "成功与失败的发布记录分开看",
};

const productProcessingSourcing: WorkspaceModule = {
  id: "product_processing_sourcing",
  label: "货源成本",
  icon: "",
  iconClass: "iconfont icon-database",
  description: "汇总各渠道采集商品的货源链接、店铺与成本价格",
  // 已合并进「核价及货源 → 货源与利润」，保留页面与路由避免旧页签失效。
  hiddenFromSidebar: true,
};

const comboGenerate: WorkspaceModule = {
  id: "combo_generate",
  label: "组合生图",
  icon: "",
  iconClass: "iconfont icon-image",
  description: "独立组合套装：套装信息→上传原图→融合主图→文本→6张成品图→独立预检",
};

const comboPromptPreset: WorkspaceModule = {
  id: "combo_prompt_preset",
  label: "提示词模板预设",
  icon: "",
  iconClass: "iconfont icon-snippets",
  description: "预设/自定义组合生图提示词模板，供组合生图板块自动填充使用",
};

const comboHistory: WorkspaceModule = {
  id: "combo_history",
  label: "历史组合套装",
  icon: "",
  iconClass: "iconfont icon-time-circle",
  description: "查看历史组合套装，可按标题模糊查询并回到组合生图继续制作",
};

const priceVerification: WorkspaceModule = {
  id: "price_verification",
  label: "核价/货源匹配",
  icon: "",
  iconClass: "iconfont icon-reconciliation",
  description: "核验价格与维护货源信息",
  // 图搜链路已下线（代码保留），入口合并进「货源与利润」。
  hiddenFromSidebar: true,
};

const sourcingLedger: WorkspaceModule = {
  id: "sourcing_ledger",
  label: "货源与利润",
  icon: "",
  iconClass: "iconfont icon-calculator",
  description: "采集货源、Temu 申报价、利润核算与入产品库",
};

/** 业务入口按数据采集、成本填入、利润核算组织，旧数据页面保留路由。 */
const orderProfitBindingModule: WorkspaceModule = {
  id: "order_profit_binding",
  label: "账号绑定",
  icon: "",
  iconClass: "iconfont icon-user",
  description: "管理 TEMU 店铺账号绑定",
};

const orderProfitCostModule: WorkspaceModule = {
  id: "order_profit_costs",
  label: "成本填入",
  icon: "",
  iconClass: "iconfont icon-calculator",
  description: "按店铺与 SKU 填写、导入及导出单件成本",
};

const orderProfitFreightModule: WorkspaceModule = {
  id: "order_profit_freight",
  label: "单号数据对齐",
  icon: "",
  iconClass: "iconfont icon-orderedlist",
  description: "XM/头程平台自动采集接口待接入；现有对齐链路可在下方打开",
};

const orderProfitReservedModule: WorkspaceModule = {
  id: "order_profit_profit",
  label: "利润核算（暂定）",
  icon: "",
  iconClass: "iconfont icon-dashboard",
  description: "利润口径待业务确认，当前不展示计算结果",
};

const orderProfitModules: WorkspaceModule[] = [
  {
    id: "order_profit_overview",
    label: "经营概览",
    icon: "",
    iconClass: "iconfont icon-dashboard",
    description: "店铺首页指标、流量分析与销量库存",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_orders",
    label: "采集数据信息",
    icon: "",
    iconClass: "iconfont icon-orderedlist",
    description: "全部/待发货/已发货/已签收/已取消订单",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_funds",
    label: "账户资金",
    icon: "",
    iconClass: "iconfont icon-accountbook-fill",
    description: "对账中心流水与结算回款",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_capture",
    label: "订单信息采集",
    icon: "",
    iconClass: "iconfont icon-cloud-download",
    description: "插件会话、一键采集与实时进度",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_records",
    label: "入库记录",
    icon: "",
    iconClass: "iconfont icon-time-circle",
    description: "订单列表/详情采集写入的批次与入库结果",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_accounts",
    label: "店铺账号",
    icon: "",
    iconClass: "iconfont icon-user",
    description: "多账号独立浏览器、自动登录与验证码在线等待",
    hiddenFromSidebar: true,
  },
];

/** 合并前的单页入口：只保留路由，避免浏览器里已保存的旧页签失效。 */
const orderProfitLegacyModules: WorkspaceModule[] = [
  {
    id: "order_profit_home",
    label: "经营概览",
    icon: "",
    iconClass: "iconfont icon-home",
    description: "Seller Central 首页指标",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_traffic",
    label: "经营概览",
    icon: "",
    iconClass: "iconfont icon-radarchart",
    description: "商品/店铺流量与转化",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_recon",
    label: "账户资金",
    icon: "",
    iconClass: "iconfont icon-accountbook",
    description: "对账中心财务流水",
    hiddenFromSidebar: true,
  },
  {
    id: "order_profit_settlement",
    label: "账户资金",
    icon: "",
    iconClass: "iconfont icon-accountbook-fill",
    description: "按 PO 单的结算回款",
    hiddenFromSidebar: true,
  },
];

const profitActivity: WorkspaceModule = {
  id: "profit_activity",
  label: "利润活动",
  icon: "",
  iconClass: "iconfont icon-calculator",
  description: "核算利润、入档并过滤活动",
};

const productLibrary: WorkspaceModule = {
  id: "profit_activity_products",
  label: "货源关联产品库",
  icon: "",
  iconClass: "iconfont icon-book",
  description: "查询、批量管理和下载利润活动产品档案",
};

const personalCenter: WorkspaceModule = {
  id: "personal_center",
  label: "个人中心",
  icon: "",
  iconClass: "iconfont icon-user",
  description: "账户资料、积分钱包、充值订单与服务器账本安全状态",
};

/** 个人中心侧栏子导航：只保留账户与消费相关面板。 */
export const personalCenterPanels: WorkspaceNavigationPanel[] = [
  { id: "wallet", label: "积分钱包", iconClass: "iconfont icon-wallet-fill" },
  { id: "usage", label: "消费流水", iconClass: "iconfont icon-accountbook-fill" },
  { id: "pricing", label: "计费规则", iconClass: "iconfont icon-calculator" },
  { id: "feedback", label: "意见反馈", iconClass: "iconfont icon-message" },
  { id: "promo", label: "推广计划", iconClass: "iconfont icon-gift" },
];

/** 系统设置侧栏子导航：从个人中心拆出，仍复用同一页面的面板。 */
export const systemSettingPanels: WorkspaceNavigationPanel[] = [
  { id: "version", label: "系统版本", iconClass: "iconfont icon-setting" },
  { id: "preferences", label: "偏好设置", iconClass: "iconfont icon-skin" },
  { id: "storage", label: "存储空间", iconClass: "iconfont icon-database" },
  { id: "migration", label: "数据迁移", iconClass: "iconfont icon-swap" },
  { id: "plugin", label: "插件设置", iconClass: "iconfont icon-link" },
];

/** AI 视频侧栏子导航：直接复用内嵌 ClipForge 的 7 个入口定义。 */
export const aiVideoPanels: WorkspaceNavigationPanel[] = AI_VIDEO_NAV.map((item) => ({
  id: item.href,
  label: item.label,
  icon: item.icon,
}));

const collectionPanel: WorkspaceModule = {
  id: "daily_selection_collection",
  label: "采集面板",
  icon: "",
  iconClass: "iconfont icon-scan",
  description: "OneBound 采集、候选商品和历史批次",
  hiddenFromSidebar: true,
};

const processingTasks: WorkspaceModule = {
  id: "product_processing_tasks",
  label: "处理任务",
  icon: "",
  iconClass: "iconfont icon-build",
  description: "处理设置、任务进度与历史记录",
  hiddenFromSidebar: true,
};

/** 图像服务下的二级分组：产品处理、POD定制、商品自定义、AI 视频。 */
const productWorkflow: WorkspaceNavigationGroup = {
  id: "product_workflow",
  label: "产品处理",
  icon: "",
  iconClass: "iconfont icon-build",
  description: "采集、处理与尺寸图制作",
  defaultChildId: "daily_selection",
  children: [collection, productProcessing, productProcessingHistory, productProcessingSourcing, dimensionCanvas],
};

const comboWorkflow: WorkspaceNavigationGroup = {
  id: "combo_workflow",
  label: "商品自定义",
  icon: "",
  iconClass: "iconfont icon-layout",
  description: "组合生图、提示词模板预设与历史组合套装",
  defaultChildId: "combo_generate",
  children: [comboGenerate, comboPromptPreset, comboHistory],
};

const podWorkflow: WorkspaceNavigationGroup = {
  id: "pod_workflow",
  label: "POD定制",
  icon: "",
  iconClass: "iconfont icon-skin",
  description: "POD 自由创意、全款直出、印花创作、爆款复刻与爆款裂变",
  // 自由创意是 POD 首项，也是点开分组时的默认落地页。
  defaultChildId: "pod_free_customization",
  children: [podFreeCustomization, podCustomization, podSemiCustomization, podReplica, podFission],
};

const aiVideoWorkflow: WorkspaceNavigationGroup = {
  // AI 视频仍是单个页签模块，侧栏按分组展开 iframe 内的 7 个入口。
  id: "ai_video",
  // 和页面模块的 label 保持一致（都带空格）：分组与扁平表不一致会被守护测试拦下
  label: "AI 视频（实验）",
  icon: "",
  iconClass: "iconfont icon-video",
  description: "通过 ClipForge 生成电商短视频",
  defaultChildId: "ai_video",
  children: [aiVideo],
  panels: aiVideoPanels,
};

/** 数据信息下的二级分组：商品核价及利润、店铺数据管理。 */
const sourcingWorkflow: WorkspaceNavigationGroup = {
  id: "sourcing_workflow",
  label: "商品核价及利润",
  icon: "",
  iconClass: "iconfont icon-audit",
  description: "核价、利润与货源产品管理",
  defaultChildId: "sourcing_ledger",
  children: [sourcingLedger, priceVerification, profitActivity, productLibrary],
};

const orderProfitWorkflow: WorkspaceNavigationGroup = {
  id: "order_profit",
  label: "数据采集",
  icon: "",
  iconClass: "iconfont icon-cloud-download",
  description: "TEMU 订单与对账采集、历史订单查询及现有 XM 对齐入口",
  defaultChildId: "order_profit_capture",
  children: [
    {
      id: "order_profit_temu_group",
      label: "TEMU 数据采集",
      icon: "",
      iconClass: "iconfont icon-cloud-download",
      description: "TEMU 订单与对账数据采集",
      defaultChildId: "order_profit_capture",
      children: [
        {
          ...orderProfitModules.find((module) => module.id === "order_profit_capture")!,
          label: "订单信息采集",
          hiddenFromSidebar: false,
        },
        {
          ...orderProfitModules.find((module) => module.id === "order_profit_orders")!,
          label: "采集数据信息",
          hiddenFromSidebar: false,
        },
      ],
    },
    {
      id: "order_profit_freight_group",
      label: "运费平台采集",
      icon: "",
      iconClass: "iconfont icon-orderedlist",
      description: "自动采集接口待接入；查看现有店小秘 XM 对齐",
      defaultChildId: "order_profit_freight",
      children: [orderProfitFreightModule],
    },
    orderProfitBindingModule,
  ],
};

const orderProfitCostWorkflow: WorkspaceNavigationGroup = {
  id: "order_profit_cost_workflow",
  label: "成本填入",
  icon: "",
  iconClass: "iconfont icon-calculator",
  description: "按 SKU 维护人工单件成本",
  defaultChildId: "order_profit_costs",
  children: [orderProfitCostModule],
};

const orderProfitProfitWorkflow: WorkspaceNavigationGroup = {
  id: "order_profit_profit_workflow",
  label: "利润核算（暂定）",
  icon: "",
  iconClass: "iconfont icon-dashboard",
  description: "利润核算规则待确认",
  defaultChildId: "order_profit_profit",
  children: [orderProfitReservedModule],
};

export const workspaceModules: WorkspaceNavigationItem[] = [
  dashboard,
  {
    // 一级分组「图像服务」：二级仍是分组，三级才是具体页面。
    id: "ai_image_service",
    label: "图像服务",
    icon: "",
    iconClass: "iconfont icon-image",
    description: "产品处理、POD定制、商品自定义与 AI 视频",
    defaultChildId: "daily_selection",
    children: [productWorkflow, podWorkflow, comboWorkflow, aiVideoWorkflow],
  },
  {
    // 海外上架：成品库在前、发布页在后 —— 进来第一眼是「有哪些成品可以发」，
    // 而不是一张空表单。
    id: "overseas_listing",
    label: "海外上架",
    icon: "",
    iconClass: "iconfont icon-upload",
    description: "Temu 商品发布：成品库 → 发布商品 → 发布历史",
    defaultChildId: "temu_draft_library",
    children: [temuDraftLibrary, temuPublish, temuPublishHistory],
  },
  {
    id: "data_insights",
    label: "数据信息",
    icon: "",
    iconClass: "iconfont icon-reconciliation",
    description: "商品核价、货源与利润活动",
    defaultChildId: "sourcing_ledger",
    children: [sourcingWorkflow],
  },
  orderProfitWorkflow,
  orderProfitCostWorkflow,
  orderProfitProfitWorkflow,
  {
    // 个人中心仍是单个页签模块，但侧栏里按分组展开二级面板。
    id: "personal_center",
    label: "个人中心",
    icon: "",
    iconClass: "iconfont icon-user",
    description: "账户资料、积分钱包、消费流水、计费规则与推广计划",
    defaultChildId: "personal_center",
    defaultPanelId: "wallet",
    children: [personalCenter],
    panels: personalCenterPanels,
  },
  {
    // 系统设置复用个人中心页面的面板，只是侧栏按一级入口独立成组。
    id: "system_settings",
    label: "系统设置",
    icon: "",
    iconClass: "iconfont icon-setting",
    description: "系统版本、偏好设置与存储空间",
    defaultChildId: "personal_center",
    defaultPanelId: "version",
    children: [personalCenter],
    panels: systemSettingPanels,
  },
];

export const workspacePageModules: WorkspaceModule[] = [
  dashboard,
  aiVideo,
  collection,
  collectionPanel,
  productProcessing,
  productProcessingHistory,
  productProcessingSourcing,
  temuPublish,
  temuDraftLibrary,
  temuPublishHistory,
  comboGenerate,
  comboPromptPreset,
  comboHistory,
  processingTasks,
  dimensionCanvas,
  podCustomization,
  podSemiCustomization,
  podFreeCustomization,
  podReplica,
  podFission,
  priceVerification,
  sourcingLedger,
  profitActivity,
  productLibrary,
  ...orderProfitModules,
  orderProfitBindingModule,
  orderProfitCostModule,
  orderProfitFreightModule,
  orderProfitReservedModule,
  ...orderProfitLegacyModules,
  personalCenter,
];
