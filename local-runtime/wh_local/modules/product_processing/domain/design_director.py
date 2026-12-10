"""设计首脑（DesignDirector）：链接信息 → 一整套出图计划（规则打分版）。

职责：拿到 title / category / vision_subject / key_info / 视觉分析结果后，在当前
环境的两套资源（19 类底图 + 19 类 7 角色组件）里挑出**最出片的一档搭配**，产出
``DesignPlan``，交给 Compositor 按图位拼装，交给生图链路做语义增强。

本版**纯规则**，不依赖任何大模型（避免「一上来又慢又不稳」）：
    品类 ──(别名映射)→ suite       每个类目一套 5 个图位的拍摄方案
    style ──→ visual_style         简约/聚焦/促销/生活 四档
    category + tag ──→ background  按风格分档选底图（保证安全区、剔除坏文件）
    style ──→ 组件配比 + 字体族
    文案 ──→ prompt_weights        控制生图提示词里各元素的占比

后续接豆包：``refine_with_model()`` 留了入口，只允许覆盖「风格 / 底色倾向 / 文案
语气」这类软字段，suite 与资源路径仍由规则层兜底（保证任何模型返回都能出图）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from .design_assets import (
    ROLE_ATMOS,
    ROLE_CTA,
    ROLE_CORNER,
    ROLE_PRICE,
    ROLE_PROP,
    ROLE_TAG,
    ROLE_TITLE,
    AssetLibrary,
    BackgroundAsset,
    CategoryAssets,
    ComponentAsset,
    load_library,
)
from .design_fonts import resolve_fonts

# ─────────────────────────────────────────────────────────────────────────────
# 图位（一套 5 张的固定语义；Compositor 按 shot_id 分派）
# ─────────────────────────────────────────────────────────────────────────────
SHOT_MAIN = "main"  # 1 干净主图
SHOT_AI = "ai_render"  # 2 AI 效果直出
SHOT_DETAIL = "detail"  # 3 细节图（≥3 处真实裁切 + 编号）
SHOT_SCENE = "scene"  # 4 使用场景图（只露手/佩戴部位）
SHOT_LONG = "long"  # 5 拼接详情图
SHOT_IDS = (SHOT_MAIN, SHOT_AI, SHOT_DETAIL, SHOT_SCENE, SHOT_LONG)
SHOT_TITLES = {
    SHOT_MAIN: "干净主图",
    SHOT_AI: "AI 效果直出",
    SHOT_DETAIL: "细节图",
    SHOT_SCENE: "使用场景图",
    SHOT_LONG: "拼接详情图",
}

# ─────────────────────────────────────────────────────────────────────────────
# 品类 → 资源库类目（19 类为准）
# ─────────────────────────────────────────────────────────────────────────────
CATEGORY_NAMES: tuple[str, ...] = (
    "CD和黑胶唱片",
    "健康和家居用品",
    "图书",
    "宠物用品",
    "家居、厨房用品",
    "家电",
    "工业和科学",
    "庭院、草坪和园艺",
    "手机和配件",
    "收藏品和工艺品",
    "服装、鞋靴和珠宝饰品",
    "服饰鞋包",
    "汽车用品",
    "玩具与游戏",
    "电子",
    "美容和个人护理",
    "艺术品、工艺品和缝纫用品",
    "视频游戏",
    "运动与户外用品",
)
_FALLBACK_CATEGORY = "健康和家居用品"

# 现有分类器 12 个 category_id → 资源类目。
_CATEGORY_ID_ALIAS: dict[str, str] = {
    "home_kitchen": "家居、厨房用品",
    "apparel_accessories": "服装、鞋靴和珠宝饰品",
    "pet_supplies": "宠物用品",
    "office_stationery": "健康和家居用品",
    "sports_outdoor": "运动与户外用品",
    "auto_accessories": "汽车用品",
    "hand_tools": "工业和科学",
    "passive_tech": "手机和配件",
    "beauty_tools": "美容和个人护理",
    "adult_games": "玩具与游戏",
    "garden_tools": "庭院、草坪和园艺",
    "general": _FALLBACK_CATEGORY,
}

# 中文/英文关键词 → 资源类目（按出现顺序打分，命中多者胜）。
_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "CD和黑胶唱片": ("cd", "黑胶", "唱片", "vinyl", "lp", "record"),
    "健康和家居用品": ("健康", "护理垫", "家居用品", "收纳", "日用", "household", "health", "storage"),
    "图书": ("图书", "书", "笔记本", "日记本", "book", "journal", "notebook"),
    "宠物用品": ("宠物", "猫", "狗", "牵引", "pet", "dog", "cat", "leash"),
    "家居、厨房用品": (
        "厨房", "锅", "餐具", "砧板", "厨具", "杯", "马克杯",
        "kitchen", "cookware", "tableware", "pan", "pot", "mug", "cup",
    ),
    "家电": ("家电", "吸尘", "咖啡机", "榨汁", "appliance", "vacuum", "blender", "coffee maker"),
    "工业和科学": ("工业", "科学", "测量", "仪器", "实验", "industrial", "scientific", "instrument", "meter"),
    "庭院、草坪和园艺": ("园艺", "花盆", "草坪", "修枝", "庭院", "garden", "planter", "lawn", "pruner"),
    "手机和配件": ("手机", "平板", "充电", "数据线", "手机壳", "phone", "tablet", "charger", "cable", "case"),
    "收藏品和工艺品": ("收藏", "纪念", "手办", "摆件", "collectible", "figurine", "ornament"),
    "服装、鞋靴和珠宝饰品": ("服装", "鞋", "靴", "首饰", "项链", "戒指", "apparel", "shoes", "jewelry", "necklace"),
    "服饰鞋包": ("服饰", "包", "背包", "帽", "围巾", "handbag", "backpack", "bag", "scarf"),
    "汽车用品": ("汽车", "车载", "车用", "行李架", "car", "auto", "vehicle", "trunk"),
    "玩具与游戏": ("玩具", "拼图", "桌游", "积木", "toy", "puzzle", "board game", "blocks"),
    "电子": (
        "电子", "耳机", "音箱", "键盘", "鼠标", "充电宝",
        "electronics", "headphone", "earbud", "earbuds", "speaker", "keyboard", "mouse", "power bank",
    ),
    "美容和个人护理": ("美容", "化妆", "护肤", "美甲", "剃", "beauty", "makeup", "skincare", "nail", "razor"),
    "艺术品、工艺品和缝纫用品": ("艺术", "绘画", "缝纫", "刺绣", "毛线", "art", "paint", "sewing", "embroidery", "yarn"),
    "视频游戏": ("游戏", "手柄", "游戏机", "电竞", "gaming", "gamepad", "console", "controller"),
    "运动与户外用品": ("运动", "健身", "瑜伽", "露营", "钓鱼", "户外", "sports", "fitness", "yoga", "camping", "outdoor"),
}

# ─────────────────────────────────────────────────────────────────────────────
# 类目 → 套装（5 个图位的拍摄方案）
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Suite:
    key: str
    label: str
    preferred_style: str  # 默认画风（会被标题关键词推翻）
    usage_mode: str  # hands / wear / operation / display
    detail_focus: tuple[str, ...]  # 细节图要抓的部位（喂给 DetailSpec）
    scene_brief: str
    long_brief: str

    def shot_spec(self, shot_id: str) -> str:
        return {
            SHOT_MAIN: "主体居中，资源库背景，贴纸与文案在同一安全区内",
            SHOT_AI: "模型直出效果图，保留商品造型与配色",
            SHOT_DETAIL: "真实裁切 " + " / ".join(self.detail_focus) + "，≥3 处编号锚点",
            SHOT_SCENE: f"真实使用场景：{self.scene_brief}",
            SHOT_LONG: f"拼接详情：{self.long_brief}",
        }[shot_id]


SUITES: dict[str, Suite] = {
    "kitchen": Suite(
        "kitchen", "厨房烹饪", "简约棚拍", "operation",
        ("锅体/内壁", "手柄与铆接", "锅盖/边缘", "底部导热层"),
        "台面上手部操作产品，只露手，不用完整人像",
        "主图 + 三处功能细节 + 使用场景竖排拼接",
    ),
    "home_living": Suite(
        "home_living", "家居收纳", "简约棚拍", "hands",
        ("材质纹理", "接缝与结构", "边角做工", "内部空间"),
        "居家空间里手部拿取/摆放产品",
        "主图 + 尺寸与材质细节 + 场景",
    ),
    "appliance": Suite(
        "appliance", "家用电器", "聚焦高光", "operation",
        ("控制面板", "出风口/喷嘴", "机身接缝", "底部/背面铭牌"),
        "厨房或客厅操作家电，只露手，不露脸",
        "主图 + 参数面板细节 + 使用场景",
    ),
    "tech": Suite(
        "tech", "数码科技", "聚焦高光", "hands",
        ("接口/按键", "屏幕/指示灯", "材质与包边", "配件组合"),
        "桌面或手持使用，手部入镜，冷调光",
        "主图 + 接口细节 + 桌面场景",
    ),
    "gaming": Suite(
        "gaming", "游戏电竞", "促销冲击", "hands",
        ("按键/摇杆", "握把纹理", "接口", "灯光特效区"),
        "手持操作游戏设备，暗调 + 氛围光，只露手",
        "主图 + 操作细节 + 对战场景",
    ),
    "apparel": Suite(
        "apparel", "服饰穿搭", "生活质感", "wear",
        ("面料纹理", "缝线工艺", "扣件/拉链", "版型剪裁"),
        "上身或手部佩戴，只露局部（手/手腕/肩颈），不露脸",
        "主图 + 面料细节 + 上身场景",
    ),
    "jewelry": Suite(
        "jewelry", "珠宝饰品", "典雅高光", "wear",
        ("宝石切面", "金属光泽", "镶嵌工艺", "扣件"),
        "手部佩戴特写，柔光，深色或丝绒底",
        "主图 + 切面细节 + 佩戴场景",
    ),
    "beauty": Suite(
        "beauty", "美容护理", "清新柔光", "hands",
        ("质地/膏体", "瓶口出液", "外壳质感", "使用动作"),
        "手部涂抹/使用，干净台面，暖白柔光",
        "主图 + 质地细节 + 使用场景",
    ),
    "pet": Suite(
        "pet", "宠物用品", "生活质感", "hands",
        ("材质安全", "结构强度", "扣具", "尺寸对比"),
        "宠物使用或手部与宠物互动，不见人像主体",
        "主图 + 材质细节 + 互动场景",
    ),
    "outdoor": Suite(
        "outdoor", "户外运动", "促销冲击", "operation",
        ("防滑纹理", "承重结构", "收纳折叠", "材质耐磨"),
        "户外/健身场景，局部肢体入镜",
        "主图 + 结构细节 + 户外场景",
    ),
    "auto": Suite(
        "auto", "汽车用品", "聚焦高光", "operation",
        ("卡扣安装", "防滑底面", "材质厚度", "适配位置"),
        "车内安装/使用，只露手，车舱内景",
        "主图 + 安装细节 + 车内场景",
    ),
    "garden": Suite(
        "garden", "庭院园艺", "生活质感", "hands",
        ("刃口/工具头", "握把", "材质防锈", "收纳挂孔"),
        "庭院或阳台手部操作，绿植背景虚化",
        "主图 + 刃口细节 + 庭院场景",
    ),
    "tools": Suite(
        "tools", "工具工业", "促销冲击", "operation",
        ("刃口/精度", "握把防滑", "材质硬度", "规格刻度"),
        "工作台手部操作，只露手",
        "主图 + 规格细节 + 作业场景",
    ),
    "toy": Suite(
        "toy", "玩具游戏", "清新活力", "hands",
        ("拼装结构", "材质安全", "玩法组合", "配件齐全度"),
        "手部拼搭/把玩，明亮桌面上",
        "主图 + 玩法细节 + 亲子场景（不见人像主体）",
    ),
    "collectible": Suite(
        "collectible", "收藏艺术", "典雅高光", "display",
        ("雕刻细节", "上色工艺", "底座", "证书/包装"),
        "展台陈列 + 手部轻托，低饱和深底",
        "主图 + 工艺细节 + 陈列场景",
    ),
    "book_media": Suite(
        "book_media", "书刊唱片", "简约棚拍", "display",
        ("封面印刷", "装帧工艺", "内页质感", "尺寸规格"),
        "桌面翻看/手部持握，暖光书房",
        "主图 + 装帧细节 + 阅读场景",
    ),
    "art_craft": Suite(
        "art_craft", "艺术手工", "生活质感", "hands",
        ("手工肌理", "材料质感", "工艺步骤", "成品细节"),
        "手工制作过程，手部特写",
        "主图 + 工艺细节 + 创作场景",
    ),
    "science": Suite(
        "science", "科学仪器", "聚焦高光", "operation",
        ("读数面板", "探头/接口", "机身结构", "配件"),
        "桌面/实验室操作，手部入镜",
        "主图 + 读数细节 + 实验场景",
    ),
    "generic": Suite(
        "generic", "通用商品", "简约棚拍", "hands",
        ("材质", "做工", "尺寸", "功能结构"),
        "真实使用环境，只露手",
        "主图 + 细节 + 使用场景",
    ),
}

# 假发/发片在平台类目里常归到「美容」，但细节部位是发丝/网帽；按美妆套装会写出
# 「滴管头 / 上皮肤」这种明显错误的卖点。用标题特判单独成套（资源类目不变）。
SUITES["wig"] = Suite(
    "wig", "假发发片", "生活质感", "wear",
    ("发丝纹理", "网帽内衬", "刘海弧度", "发尾做工"),
    "头模或支架展示，只露无五官头模，不用真人",
    "主图 + 发丝细节 + 佩戴场景",
)

_CATEGORY_SUITE: dict[str, str] = {
    "CD和黑胶唱片": "book_media",
    "健康和家居用品": "home_living",
    "图书": "book_media",
    "宠物用品": "pet",
    "家居、厨房用品": "kitchen",
    "家电": "appliance",
    "工业和科学": "science",
    "庭院、草坪和园艺": "garden",
    "手机和配件": "tech",
    "收藏品和工艺品": "collectible",
    "服装、鞋靴和珠宝饰品": "apparel",
    "服饰鞋包": "apparel",
    "汽车用品": "auto",
    "玩具与游戏": "toy",
    "电子": "tech",
    "美容和个人护理": "beauty",
    "艺术品、工艺品和缝纫用品": "art_craft",
    "视频游戏": "gaming",
    "运动与户外用品": "outdoor",
}

# ─────────────────────────────────────────────────────────────────────────────
# 画风（visual_style）→ 底图张力 / 组件配比 / 字体族
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class VisualStyle:
    key: str
    label: str
    tension_pref: tuple[str, ...]  # 底图张力偏好（按序）
    roles: tuple[str, ...]  # 该画风用哪些组件角色（按层序）
    font_family: str
    accent: tuple[int, int, int]

    def role_alpha(self, role: str) -> float:
        return {
            ROLE_ATMOS: 0.55,
            ROLE_TITLE: 0.88,
            ROLE_TAG: 0.86,
            ROLE_CORNER: 0.9,
            ROLE_PRICE: 0.88,
            ROLE_CTA: 0.92,
            ROLE_PROP: 0.8,
        }[role]


VISUAL_STYLES: dict[str, VisualStyle] = {
    "简约棚拍": VisualStyle(
        "简约棚拍", "极简洁净", ("low", "mid"), (ROLE_ATMOS, ROLE_TITLE, ROLE_TAG),
        "geometric", (24, 26, 30),
    ),
    "聚焦高光": VisualStyle(
        "聚焦高光", "聚焦质感", ("mid", "high"), (ROLE_ATMOS, ROLE_TITLE, ROLE_CORNER, ROLE_TAG),
        "tech", (18, 20, 28),
    ),
    "促销冲击": VisualStyle(
        "促销冲击", "促销冲击", ("high", "mid"), (ROLE_ATMOS, ROLE_TITLE, ROLE_TAG, ROLE_PRICE, ROLE_CTA),
        "display", (232, 74, 36),
    ),
    "生活质感": VisualStyle(
        "生活质感", "生活场景", ("mid", "low"), (ROLE_ATMOS, ROLE_PROP, ROLE_TITLE, ROLE_TAG),
        "rounded", (120, 96, 70),
    ),
    "典雅高光": VisualStyle(
        "典雅高光", "典雅高定", ("high", "mid"), (ROLE_ATMOS, ROLE_TITLE, ROLE_CORNER),
        "serif", (150, 120, 70),
    ),
    "清新活力": VisualStyle(
        "清新活力", "清新活泼", ("low", "mid"), (ROLE_ATMOS, ROLE_TITLE, ROLE_TAG, ROLE_CTA),
        "rounded", (36, 160, 200),
    ),
    "清新柔光": VisualStyle(
        "清新柔光", "干净柔光", ("low", "mid"), (ROLE_ATMOS, ROLE_TITLE, ROLE_TAG),
        "humanist", (232, 168, 178),
    ),
}

_STYLE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("促销冲击", ("促销", "限时", "爆款", "秒杀", "deal", "sale", "hot", "flash", "prime")),
    ("典雅高光", ("高雅", "奢华", "轻奢", "礼盒", "限量", "luxury", "premium", "elegant", "gift")),
    ("清新活力", ("儿童", "宝宝", "卡通", "可爱", "kids", "cute", "cartoon", "fun")),
    ("聚焦高光", ("专业", "科技", "旗舰", "电竞", "pro", "tech", "gaming", "professional")),
    ("生活质感", ("居家", "生活", "自然", "手工", "cozy", "home", "natural", "handmade")),
    ("清新柔光", ("温和", "敏感", "干净", "gentle", "clean", "natural", "sensitive")),
)

# 每个图位的元素占比（prompt_weights）：给生图提示词做加权控制。
_WEIGHT_TEMPLATES: dict[str, dict[str, float]] = {
    SHOT_MAIN: {"product": 0.70, "background": 0.15, "decor": 0.10, "text": 0.05},
    SHOT_AI: {"product": 0.60, "background": 0.20, "effects": 0.15, "text": 0.05},
    SHOT_DETAIL: {"product": 0.80, "background": 0.10, "annotation": 0.10},
    SHOT_SCENE: {"product": 0.45, "scene": 0.35, "hands": 0.15, "text": 0.05},
    SHOT_LONG: {"product": 0.55, "background": 0.15, "decor": 0.15, "text": 0.15},
}


# ─────────────────────────────────────────────────────────────────────────────
# 计划结构
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class ShotSpec:
    shot_id: str
    title: str
    brief: str
    prompt_weights: dict[str, float] = field(default_factory=dict)
    component_roles: tuple[str, ...] = ()
    background: BackgroundAsset | None = None


@dataclass
class DesignPlan:
    suite: Suite
    category_key: str
    visual_style: VisualStyle
    color_hint: str
    font_family: str
    fonts: dict[str, str]
    background_ref: Path | None
    component_refs: dict[str, ComponentAsset]
    copy: dict[str, str]
    product_anchor: dict[str, float]
    detail_points: tuple[str, ...]
    shot_specs: tuple[ShotSpec, ...]
    usage_mode: str
    style_brief: str
    # 细节图上的英文标点（与 detail_points 对齐；成品图只用这套文字）
    detail_labels: tuple[str, ...] = ()
    # 细节图每点的英文短句（与 detail_labels 对齐；空则用 Compositor 的内置句）
    detail_notes: tuple[str, ...] = ()
    # 豆包给出的画面元素配比（英文元素名, 百分比，合计 100）；空则用规则权重模板
    element_plan: tuple[tuple[str, int], ...] = ()
    # 调试/审计：规则打分明细
    scores: dict[str, float] = field(default_factory=dict)

    def shot(self, shot_id: str) -> ShotSpec | None:
        return next((item for item in self.shot_specs if item.shot_id == shot_id), None)


# ─────────────────────────────────────────────────────────────────────────────
# 规则层
# ─────────────────────────────────────────────────────────────────────────────
def resolve_category_key(
    category: str = "", title: str = "", library: AssetLibrary | None = None
) -> str:
    """任意类目文本/标题 → 19 个资源类目之一。"""
    names = set(library.categories) if library else set(CATEGORY_NAMES)
    raw = str(category or "").strip()
    if raw in names:
        return raw
    if raw in _CATEGORY_ID_ALIAS and _CATEGORY_ID_ALIAS[raw] in names:
        return _CATEGORY_ID_ALIAS[raw]
    haystack = f"{category} {title}".lower()
    scores: dict[str, int] = {}
    for name, keywords in _CATEGORY_KEYWORDS.items():
        if name not in names:
            continue
        hits = sum(1 for word in keywords if word in haystack)
        if hits:
            scores[name] = hits
    if scores:
        return max(scores, key=lambda key: (scores[key], -CATEGORY_NAMES.index(key)))
    # 中文子串兜底：「家居、厨房用品」这类完全包含关系
    for name in names:
        core = re.sub(r"[、和与]", "", name)
        if core and (core in raw or name in raw):
            return name
    fallback = _FALLBACK_CATEGORY if _FALLBACK_CATEGORY in names else sorted(names)[0]
    return fallback


def resolve_visual_style(
    suite: Suite, title: str = "", key_info: str = "", category: str = ""
) -> VisualStyle:
    """标题关键词 > 类目默认画风。"""
    haystack = f"{title} {key_info} {category}".lower()
    for style_key, keywords in _STYLE_KEYWORDS:
        if any(word in haystack for word in keywords):
            return VISUAL_STYLES[style_key]
    return VISUAL_STYLES.get(suite.preferred_style) or VISUAL_STYLES["简约棚拍"]


def _rank_backgrounds(
    category_assets: CategoryAssets | None, visual_style: VisualStyle, seed: str
) -> list[BackgroundAsset]:
    """按张力偏好打分，同分用稳定哈希打散（同链接结果可复现）。"""
    if category_assets is None or not category_assets.backgrounds:
        return []
    pref = {tension: index for index, tension in enumerate(visual_style.tension_pref)}
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()

    def score(item: BackgroundAsset) -> tuple[int, int]:
        base = 10 - 4 * pref.get(item.tension, len(pref))
        jitter = int(hashlib.sha1(f"{digest}{item.bkg_id}".encode()).hexdigest()[:4], 16) % 7
        return base, -jitter

    return sorted(category_assets.backgrounds, key=score, reverse=True)


def _pick_backgrounds(
    ranked: list[BackgroundAsset], count: int
) -> list[BackgroundAsset]:
    """保证前两张尽量不同张力，避免 5 张图底色全是同一档。"""
    if not ranked:
        return []
    picked: list[BackgroundAsset] = []
    used_tension: set[str] = set()
    for item in ranked:
        if len(picked) >= count:
            break
        if item.tension in used_tension and len(used_tension) < len(set(b.tension for b in ranked)):
            continue
        picked.append(item)
        used_tension.add(item.tension)
    for item in ranked:
        if len(picked) >= count:
            break
        if item not in picked:
            picked.append(item)
    return picked


def _pick_components(
    category_assets: CategoryAssets | None, visual_style: VisualStyle
) -> dict[str, ComponentAsset]:
    """按角色取组件，并让同一张图里**尽量不重复用同一张 PNG**。

    CSV 里每类只有 4 张透明 PNG，却被复用成 16 个语义行；直接取「每个角色第一张」
    会让标题框和角标撞成同一张图。这里按角色顺序挑「本图尚未用过」的文件，
    都用过了才允许复用。
    """
    result: dict[str, ComponentAsset] = {}
    if category_assets is None:
        return result
    used: set[Path] = set()
    for role in visual_style.roles:
        candidates = category_assets.by_role(role)
        if not candidates:
            continue
        pick = next((item for item in candidates if item.path not in used), candidates[0])
        used.add(pick.path)
        result[role] = pick
    return result


def _pick_components_with_fallback(
    library: AssetLibrary | None,
    category_assets: CategoryAssets | None,
    visual_style: VisualStyle,
) -> dict[str, ComponentAsset]:
    result = _pick_components(category_assets, visual_style)
    if library is None:
        return result
    fallback = library.get(_FALLBACK_CATEGORY)
    for role in visual_style.roles:
        if role in result or fallback is None:
            continue
        candidates = fallback.by_role(role)
        if candidates:
            result[role] = candidates[0]
    return result


def _product_anchor(vision_subject: dict | None) -> dict[str, float]:
    """主体在主图里的建议锚点（归一化 0-1）。

    有视觉分析时取主件 bbox 中心；没有则用「中心偏下」的安全位（台面构图）。
    """
    center = {"x": 0.5, "y": 0.52, "scale": 0.62}
    if not isinstance(vision_subject, dict):
        return center
    for item in vision_subject.get("distinct_items") or []:
        if not isinstance(item, dict):
            continue
        bbox = item.get("bbox") or {}
        try:
            x0, y0 = float(bbox.get("x0", 0)), float(bbox.get("y0", 0))
            x1, y1 = float(bbox.get("x1", 0)), float(bbox.get("y1", 0))
        except (TypeError, ValueError):
            continue
        width = max(0.0, x1 - x0)
        height = max(0.0, y1 - y0)
        if width <= 0 or height <= 0:
            continue
        # scale 是「主体长边占画布边长」的目标比例：视觉 bbox 在原图里占得越大，
        # 拼到主图上也该越大，但夹在 0.45-0.78，保证四周留出背景与标题空间。
        span = max(width, height)
        center = {
            "x": round(min(1.0, max(0.0, (x0 + x1) / 2)), 3),
            "y": round(min(1.0, max(0.0, (y0 + y1) / 2)), 3),
            "scale": round(min(0.78, max(0.45, 0.42 + span * 0.55)), 3),
        }
        break
    return center


# 套装英文标签（成品图全英文，标签只能用这里，不能用中文 label）。
SUITE_LABEL_EN: dict[str, str] = {
    "kitchen": "KITCHEN",    "home_living": "HOME",
    "appliance": "APPLIANCE",
    "tech": "TECH",
    "gaming": "GAMING",
    "apparel": "STYLE",
    "jewelry": "JEWELRY",
    "beauty": "BEAUTY",
    "pet": "PET",
    "outdoor": "OUTDOOR",
    "auto": "AUTO",
    "garden": "GARDEN",
    "tools": "TOOLS",
    "toy": "PLAY",
    "collectible": "COLLECT",
    "book_media": "MEDIA",
    "art_craft": "CRAFT",
    "science": "LAB",
    "wig": "WIG",
    "generic": "NEW",
}

# 细节图的英文标点（成品图绝不出现中文）：按套装给 3-4 个可裁切的真实部位。
# 顺序与 ``Suite.detail_focus`` 对齐，仅用于版式文字与裁切提示，不影响生图。
DETAIL_POINTS_EN: dict[str, tuple[str, ...]] = {
    "kitchen": ("Riveted Handle", "Inner Coating", "Rim & Edge", "Heat Base"),
    "home_living": ("Material Grain", "Seam & Joint", "Corner Finish", "Inner Space"),
    "appliance": ("Control Panel", "Air Outlet", "Body Seam", "Base Plate"),
    "tech": ("Ports & Keys", "Status Light", "Edge Finish", "In the Box"),
    "gaming": ("Buttons & Sticks", "Grip Texture", "Ports", "Light Zone"),
    "apparel": ("Fabric Weave", "Stitch Line", "Zip & Buckle", "Cut & Fit"),
    "jewelry": ("Stone Facets", "Metal Sheen", "Setting Craft", "Clasp"),
    "beauty": ("Cream Texture", "Dropper Tip", "Shell Finish", "On Skin"),
    "pet": ("Safe Material", "Build Strength", "Buckle", "Size Compare"),
    "outdoor": ("Anti-Slip Grip", "Load Frame", "Fold & Store", "Wear Layer"),
    "auto": ("Clip Mount", "Anti-Slip Base", "Material Thickness", "Fit Point"),
    "garden": ("Blade & Head", "Handle Grip", "Rust Proof", "Hang Hole"),
    "tools": ("Precision Edge", "Grip Guard", "Hardness", "Scale Mark"),
    "toy": ("Build Joint", "Safe Material", "Play Mode", "Full Set"),
    "collectible": ("Carved Detail", "Paint Finish", "Base Stand", "Certificate"),
    "book_media": ("Cover Print", "Binding Craft", "Inner Page", "Size Spec"),
    "art_craft": ("Hand Texture", "Material Feel", "Craft Step", "Final Piece"),
    "science": ("Readout Panel", "Probe & Port", "Body Build", "Accessories"),
    "wig": ("Hair Strands", "Cap & Lace", "Fringe Line", "Ends & Density"),
    "generic": ("Material", "Build", "Size", "Function"),
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 场景图/长图上的英文小标题（成品图不出现中文，也不能塞拍摄指令）。
SCENE_CAPTION_EN: dict[str, str] = {
    "kitchen": "IN THE KITCHEN",
    "home_living": "AT HOME",
    "appliance": "IN DAILY USE",
    "tech": "ON YOUR DESK",
    "gaming": "IN THE GAME",
    "apparel": "ON THE BODY",
    "jewelry": "ON THE SKIN",
    "beauty": "IN YOUR ROUTINE",
    "pet": "WITH YOUR PET",
    "outdoor": "OUTDOORS",
    "auto": "IN THE CAR",
    "garden": "IN THE GARDEN",
    "tools": "ON THE JOB",
    "toy": "PLAY TIME",
    "collectible": "ON DISPLAY",
    "book_media": "ON THE SHELF",
    "art_craft": "MADE BY HAND",
    "science": "IN THE LAB",
    "wig": "ON THE WIG STAND",
    "generic": "IN REAL USE",
}


def scene_caption(suite_key: str) -> str:
    return SCENE_CAPTION_EN.get(suite_key, SCENE_CAPTION_EN["generic"])


# 场景生图的「环境」一句（英文提示词，接豆包/方舟生图直接可用）。
SCENE_SETUP_EN: dict[str, str] = {
    "kitchen": "a bright modern kitchen countertop with a marble surface, soft window light",
    "home_living": "a warm minimal living room, wooden shelf and linen textures",
    "appliance": "a clean modern kitchen or living room, bright daylight",
    "tech": "a tidy desk with a laptop edge and cool ambient light",
    "gaming": "a dark gaming desk with soft RGB rim light",
    "apparel": "a soft neutral studio corner with natural fabric background",
    "jewelry": "a dark velvet surface with elegant soft light",
    "beauty": "a clean bathroom shelf with warm white light and green accents",
    "pet": "a cozy home floor with a soft rug, warm daylight",
    "outdoor": "an outdoor trail or gym setting with natural daylight",
    "auto": "a modern car interior, daylight through the windows",
    "garden": "a sunny garden or balcony with blurred greenery",
    "tools": "a workshop bench with natural light",
    "toy": "a bright playroom table with soft daylight",
    "collectible": "a low-key display shelf with museum-style lighting",
    "book_media": "a calm reading corner with a wooden shelf",
    "art_craft": "a craft table with brushes and paper textures",
    "science": "a clean lab bench with neutral light",
    "wig": "a bright salon-style vanity with a neutral backdrop",
    "generic": "a clean modern interior with soft daylight",
}

# usage_mode → 画面里「谁在操作」的写法（用户硬性要求：只露手/佩戴部位，绝不露脸）
_SCENE_ACTION_EN: dict[str, str] = {
    # 手绝不包裹/穿插商品：细长、铰接类（钳子/撬棍/剪刀）一旦被手指包住，
    # 模型必须推断被遮挡的结构，把手极易错位、数量变多、左右不对称。
    "hands": "the product lies complete and fully visible on the surface, one adult hand rests beside it or hovers above without covering it",
    "wear": "the product is worn on the body; only the wearing part (hand, wrist, neck) is visible",
    "operation": "the product lies complete and fully visible while one adult hand reaches towards it from the side, never gripping or covering the body",
    "display": "the product stands on display, one hand lightly touches it at the base only",
}

# usage_mode → 「被作用对象」的英文举例（证明真实使用，同时不误导品类）
_SCENE_PROOF_EN: dict[str, str] = {
    "hands": "the surface it works on (food in the pan, cream on the skin, a page being turned)",
    "wear": "the skin or fabric it rests on, at real scale",
    "operation": "the surface or material it acts on",
    "display": "the shelf or stand it sits on",
}


def build_scene_prompt(plan: DesignPlan, *, title: str = "") -> str:
    """构造「使用场景图」的生图提示词（英文、1:1、非亚裔、商品保真）。

    假发/服饰/珠宝这类「穿戴品」不做人体佩戴场景：生成出来必然是「无脸真人」，
    恐怖谷且人种不可控。改为纯陈列（光滑陈列头模 / 平铺台面），画面里没有人。
    """
    subject = _latin_only(str(title or "").strip())[:120] or "the product"
    if plan.suite.key in _WEAR_SUITES:
        return (
            "Photorealistic e-commerce product display photo, square 1:1 composition.\n"
            f"Product: {subject}.\n"
            "Display the product on a smooth matte display bust or laid flat on a clean "
            "marble surface. The display form is a featureless product stand: no eyes, no "
            "nose, no mouth, no skin texture, not a human head.\n"
            "Absolutely no human being in the frame: no person, no body, no torso, no arms, "
            "no hands, no face.\n"
            "Keep the product complete and identical to the reference photo: same shape, "
            "color, texture, length and density, no missing strands.\n"
            f"{_weight_line(plan, SHOT_SCENE)}\n"
            "Soft studio lighting, clean neutral background, product in the center safe area.\n"
            "No text, no letters, no watermark, no logo, no collage, no mirror reflection "
            "of a person."
        )
    setup = SCENE_SETUP_EN.get(plan.suite.key, SCENE_SETUP_EN["generic"])
    action = _SCENE_ACTION_EN.get(plan.usage_mode, _SCENE_ACTION_EN["hands"])
    proof = _SCENE_PROOF_EN.get(plan.usage_mode, _SCENE_PROOF_EN["operation"])
    return (
        "Photorealistic e-commerce lifestyle photo, square 1:1 composition.\n"
        f"Product: {subject}.\n"
        f"Setting: {setup}.\n"
        f"Action: {action}.\n"
        f"{_HAND_RULE}\n"
        f"{_NO_FACE_RULE}\n"
        "The product must stay complete and identical to the reference photo: same shape, "
        "color, material, proportions and details.\n"
        "Preserve the exact silhouette: same number of handles (pliers or cutters: exactly "
        "two, symmetric), same length-to-width ratio, same angles; never add, merge, shorten, "
        "bend or move any part.\n"
        f"Show {proof} to prove real use.\n"
        "Natural light, shallow depth of field, product in the center safe area, "
        "clean uncluttered background.\n"
        "No text, no letters, no watermark, no logo, no collage, no extra fingers."
    )


# 穿戴类（假发/服饰/珠宝）一律走纯陈列，不出现任何人体
_WEAR_SUITES = ("wig", "apparel", "jewelry")

# 人种口径（用户明确）：出现手时必须是白人，不得是亚裔
_HAND_RULE = (
    "If a hand enters the frame it must be a fair-skinned Western Caucasian adult hand — "
    "never an Asian hand or Asian person."
)

# 人像口径：允许光滑无特征的陈列头模，绝不允许「去掉五官的真人头」
_NO_FACE_RULE = (
    "Any head form in the frame must be a smooth featureless display stand, "
    "never a realistic human head with facial features removed. "
    "Never show a human face, eyes, nose, mouth, portrait or person."
)


def _weight_line(plan: DesignPlan | None, shot_id: str) -> str:
    """输出一句英文配比：优先用豆包给的元素占比，缺失则回退规则权重模板。"""
    if plan is not None and plan.element_plan:
        parts = [f"{name} {weight}%" for name, weight in plan.element_plan]
        return "Frame budget: " + ", ".join(parts) + "."
    weights = _WEIGHT_TEMPLATES.get(shot_id) or {}
    parts = [f"{key} {int(round(value * 100))}%" for key, value in weights.items()]
    return "Frame budget: " + ", ".join(parts) + "." if parts else ""


def _normalize_elements(raw: object, *, limit: int = 5) -> tuple[tuple[str, int], ...]:
    """校验豆包返回的元素配比：英文名、3-5 条、权重归一到 100。"""
    items: list[tuple[str, float]] = []
    for entry in raw if isinstance(raw, list) else []:
        name = ""
        weight: float = 0.0
        if isinstance(entry, dict):
            name = _latin_only(str(entry.get("name") or entry.get("element") or "").strip())
            try:
                weight = float(entry.get("weight") or 0)
            except (TypeError, ValueError):
                weight = 0.0
        elif isinstance(entry, str):
            name = _latin_only(entry.strip())
            weight = 1.0
        name = name.strip()[:40]
        if not name or weight <= 0:
            continue
        items.append((name, weight))
    if len(items) < 3:
        return ()
    items = items[:limit]
    total = sum(weight for _, weight in items)
    if total <= 0:
        return ()
    scaled = [(name, max(1, int(round(weight / total * 100)))) for name, weight in items]
    # 四舍五入后补差，确保合计正好 100（提示词里写死百分比更好控）
    diff = 100 - sum(weight for _, weight in scaled)
    if scaled:
        name, weight = scaled[0]
        scaled[0] = (name, max(1, weight + diff))
    return tuple(scaled)


def build_main_prompt(plan: DesignPlan, *, title: str = "") -> str:
    """构造「干净主图」的生图提示词：商品图 + 资源库底图两张参考 → AI 融合。"""
    subject = _latin_only(str(title or "").strip())[:120] or "the product"
    tone = _latin_only(str(plan.color_hint or "").strip())[:60]
    lines = [
        "Photo compositing task for an e-commerce hero image, square 1:1.",
        "Image 1 is the product. Image 2 is the background scene.",
        f"Product: {subject}.",
        "Place the product from image 1 into the scene of image 2, resting naturally on the "
        "surface with a soft contact shadow.",
        "Keep the product exactly as in image 1: same shape, color, material and details, "
        "no redrawing, no color shift, no missing parts.",
        # 细长/铰接类（钳子/撬棍/剪刀/扳手）最容易被模型「重算结构」：把手数量变多、
        # 左右不对称、长度比例被压缩。下面两句是硬约束，不依赖模型自觉。
        "Preserve the exact silhouette and proportions of image 1: same number of handles "
        "(for pliers or cutters exactly two, symmetric about the pivot), same length-to-width "
        "ratio, same angles and same joint positions.",
        "Never add, merge, shorten, bend or move handles, jaws or joints. Do not invent extra "
        "parts that are not visible in image 1.",
        "Match the lighting direction, color temperature and perspective of the background.",
        _weight_line(plan, SHOT_MAIN),
        "Keep the product centered and leave clean empty space at the top for typography.",
    ]
    if tone:
        lines.append(f"Color direction: {tone}.")
    lines.extend(
        [
            _NO_FACE_RULE,
            "No hands, no people, no text, no letters, no watermark, no logo, no border.",
        ]
    )
    return "\n".join(lines)


def build_detail_prompt(plan: DesignPlan, *, title: str = "") -> str:
    """构造「细节图」的生图提示词：一张大幅微距特写，用于本地裁切 + 编号标注。"""
    subject = _latin_only(str(title or "").strip())[:120] or "the product"
    points = ", ".join((plan.detail_labels or plan.detail_points or ("material", "edge", "finish"))[:4])
    return (
        "Photorealistic macro close-up product photography for e-commerce, square 1:1.\n"
        f"Product: {subject}.\n"
        f"Show real material detail of: {points}. Fill the frame with the product surface, "
        "sharp focus, visible texture and craftsmanship.\n"
        "The product must stay identical to the reference photo: same color and material, "
        "no invented parts.\n"
        f"{_weight_line(None, SHOT_DETAIL)}\n"
        f"{_NO_FACE_RULE}\n"
        "No text, no letters, no watermark, no logo, no collage, no border."
    )


def _latin_only(text: str) -> str:
    """成品图全英文：含汉字的文案直接判空（宁可少一行，不出现中文乱入）。"""
    value = " ".join(str(text or "").split())
    return "" if _CJK_RE.search(value) else value


def _build_copy(title: str, key_info: str, suite: Suite) -> dict[str, str]:
    """规则版文案：标题取商品名首段，副文案用商品自身的卖点/材质（仅非中文）。

    ``subline`` 绝不能塞拍摄指令（"只露手" 是给生图模型的话，不是给买家看的文案）——
    没拿到可用 key_info 时留空，由 Compositor 只用标题 + 标签排版。
    """
    headline = _latin_only(re.split(r"[,，|｜\-–—]", str(title or "").strip())[0][:60])
    if not headline:
        headline = SUITE_LABEL_EN.get(suite.key, "NEW").title()
    subline = _latin_only(key_info)[:80]
    return {
        "headline": headline,
        "subline": subline,
        "tag": SUITE_LABEL_EN.get(suite.key, "NEW"),
        "cta": "SHOP NOW",
    }


def build_design_plan(
    title: str = "",
    category: str = "",
    vision_subject: dict | None = None,
    key_info: str = "",
    *,
    library: AssetLibrary | None = None,
    seed: str = "",
) -> DesignPlan:
    """规则打分：链接信息 → DesignPlan（不触发生图，纯本地毫秒级）。"""
    lib = library if library is not None else load_library()
    category_key = resolve_category_key(category, title, lib)
    suite_key = _CATEGORY_SUITE.get(category_key, "generic")
    # 服饰类目里珠宝/首饰首独立套装（切面细节 + 佩戴场景与服装不同）。
    if suite_key == "apparel" and any(
        word in f"{title} {key_info}".lower()
        for word in ("necklace", "ring", "jewelry", "jewellery", "earring", "bracelet", "项链", "戒指", "耳环", "手链")
    ):
        suite_key = "jewelry"
    # 假发/发片：类目常被判成美妆，但细节是发丝/网帽，单独成套。
    if any(
        word in f"{title} {key_info}".lower()
        for word in ("wig", "hair extension", "hairpiece", "hair piece", "假发", "发片", "刘海片")
    ):
        suite_key = "wig"
    suite = SUITES[suite_key]
    visual_style = resolve_visual_style(suite, title, key_info, category_key)

    category_assets = lib.get(category_key) if lib else None
    seed_text = seed or f"{category_key}|{title}|{visual_style.key}"
    backgrounds = _pick_backgrounds(_rank_backgrounds(category_assets, visual_style, seed_text), len(SHOT_IDS))
    components = _pick_components_with_fallback(lib, category_assets, visual_style)
    fonts = resolve_fonts(category_key, visual_style.font_family)

    anchor = _product_anchor(vision_subject)
    detail_points = suite.detail_focus
    if isinstance(vision_subject, dict):
        dist = [
            str(item.get("name", "")).strip()
            for item in vision_subject.get("distinct_items") or []
            if isinstance(item, dict) and str(item.get("name", "")).strip()
        ]
        if dist:
            detail_points = tuple(dict.fromkeys(dist))[:4]

    shots: list[ShotSpec] = []
    for index, shot_id in enumerate(SHOT_IDS):
        bg = backgrounds[index] if index < len(backgrounds) else (backgrounds[0] if backgrounds else None)
        roles = visual_style.roles
        if shot_id == SHOT_DETAIL:
            roles = (ROLE_TITLE, ROLE_TAG, ROLE_CORNER)
        elif shot_id == SHOT_SCENE:
            roles = (ROLE_ATMOS, ROLE_PROP, ROLE_TITLE)
        elif shot_id == SHOT_AI:
            roles = tuple(role for role in roles if role != ROLE_TITLE)
        shots.append(
            ShotSpec(
                shot_id=shot_id,
                title=SHOT_TITLES[shot_id],
                brief=suite.shot_spec(shot_id),
                prompt_weights=dict(_WEIGHT_TEMPLATES[shot_id]),
                component_roles=roles,
                background=bg,
            )
        )

    return DesignPlan(
        suite=suite,
        category_key=category_key,
        visual_style=visual_style,
        color_hint=_tone_hint(category_assets, visual_style),
        font_family=visual_style.font_family,
        fonts=fonts,
        background_ref=backgrounds[0].path if backgrounds else None,
        component_refs=components,
        copy=_build_copy(title, key_info, suite),
        product_anchor=anchor,
        detail_points=detail_points,
        shot_specs=tuple(shots),
        usage_mode=suite.usage_mode,
        style_brief=category_assets.style_brief if category_assets else "",
        detail_labels=DETAIL_POINTS_EN.get(suite.key, DETAIL_POINTS_EN["generic"]),
    )


def _tone_hint(category_assets: CategoryAssets | None, visual_style: VisualStyle) -> str:
    if category_assets and category_assets.tone:
        return category_assets.tone
    return visual_style.label


def refine_with_model(plan: DesignPlan, model_hint: dict) -> DesignPlan:
    """豆包语义增强：只覆盖软字段，硬资源（套装/底图/组件）仍由规则兜底。

    ``model_hint`` 允许键：``visual_style``（画风 key）、``color_hint``、
    ``headline`` / ``subline`` / ``tag``、``detail_labels`` / ``detail_notes``（list）。
    非法值一律忽略——模型挂掉或胡说时，行为与规则版完全一致。
    所有文字字段强制过 ``_latin_only``：成品图不能出现中文。
    """
    style_key = str(model_hint.get("visual_style", "")).strip()
    if style_key in VISUAL_STYLES:
        plan.visual_style = VISUAL_STYLES[style_key]
        plan.fonts = resolve_fonts(plan.category_key, plan.visual_style.font_family)
        plan.font_family = plan.visual_style.font_family
    color = _latin_only(str(model_hint.get("color_hint", "")).strip())
    if color:
        plan.color_hint = color[:40]
    for key in ("headline", "subline"):
        value = _latin_only(str(model_hint.get(key, "")).strip())
        if value:
            plan.copy[key] = value[:90]
    tag = _latin_only(str(model_hint.get("tag", "")).strip()).upper()
    if tag:
        plan.copy["tag"] = tag[:14]

    labels = [
        _latin_only(str(item).strip())[:40]
        for item in model_hint.get("detail_labels") or []
        if str(item).strip()
    ]
    labels = [item for item in labels if item]
    if len(labels) >= len(plan.detail_labels or ()) >= 1:
        plan.detail_labels = tuple(labels[: len(plan.detail_labels)])

    notes = [
        _latin_only(str(item).strip())[:110]
        for item in model_hint.get("detail_notes") or []
        if str(item).strip()
    ]
    notes = [item for item in notes if item]
    if notes:
        plan.detail_notes = tuple(notes[:4])

    elements = _normalize_elements(model_hint.get("elements"))
    if elements:
        plan.element_plan = elements
    return plan


# ─────────────────────────────────────────────────────────────────────────────
# 豆包语义增强：提示词 + 响应解析（失败返回空 dict，调用方按规则版继续）
# ─────────────────────────────────────────────────────────────────────────────
_REFINE_SYSTEM = (
    "You are an e-commerce art director. Given a product listing, you pick the visual "
    "style and write short English copy for a 5-image design set. Output ONLY a JSON "
    "object, no markdown, no explanations."
)


def build_refine_messages(
    plan: DesignPlan,
    *,
    title: str,
    category: str = "",
    key_info: str = "",
) -> list[dict[str, str]]:
    """构造「设计增强」一次问答的消息（只让它选风格 + 写文案 + 定元素配比）。"""
    styles = " | ".join(VISUAL_STYLES.keys())
    label_slots = list(plan.detail_labels) or ["Detail"]
    schema = (
        '{"visual_style": "<one of the given styles>", '
        '"color_hint": "<2-4 English words>", '
        '"headline": "<max 7 words, Title Case>", '
        '"subline": "<max 12 words, one factual benefit>", '
        '"tag": "<ONE uppercase word>", '
        '"detail_labels": ["<2-3 words>", ...], '
        '"detail_notes": ["<max 12 words, factual>", ...], '
        '"elements": [{"name": "<2-4 English words>", "weight": <int>}, ...]}'
    )
    facts = f"key info: {key_info}" if key_info.strip() else "key info: (none)"
    user = (
        f"Product title: {title}\n"
        f"Category: {category or plan.category_key}\n"
        f"Detected type: {plan.suite.label}\n"
        f"Allowed visual styles: {styles}\n"
        f"{facts}\n"
        f"detail_labels must contain exactly {len(label_slots)} items; "
        f"detail_notes must contain exactly {len(label_slots)} items, "
        f"each describing one of these focus points: {', '.join(label_slots)}.\n"
        "elements describes how much of the hero frame each visual element should take: "
        "use exactly these four names in this order — product, background, props, lighting — "
        "with integer weights summing to exactly 100, product usually between 55 and 75.\n"
        "Rules: English only, no emoji, no prices, no brand claims, no invention beyond "
        "the title and key info. Choose the visual style that fits the product itself "
        "(everyday household or kitchen items should stay clean/minimal, not luxury). "
        "Return the JSON object only.\n"
        f"Schema: {schema}"
    )
    return [
        {"role": "system", "content": _REFINE_SYSTEM},
        {"role": "user", "content": user},
    ]


def parse_refine_response(text: str) -> dict:
    """解析模型返回的 JSON（容忍 ```json 围栏与前后噪声）；失败返回 {}。"""
    import json

    raw = str(text or "").strip()
    if not raw:
        return {}
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start : end + 1])
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}