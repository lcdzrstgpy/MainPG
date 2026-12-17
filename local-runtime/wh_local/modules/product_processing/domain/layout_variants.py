"""精选处理的版式结构（骨架）注册表。

一张营销图 = 内容块（标题/短词/药丸/细节卡/编号点）+ 一种结构骨架：

    S1 上下分栏  照片占上部，底部白色信息带
    S2 左右分栏  照片满高占一侧，另一侧信息栏
    S3 满版叠加  照片铺满，标题/标签叠加在照片留白区
    S4 贴边大卡  暖色页面 + 圆角大图卡 + 周围信息

结构只影响本地排版，不影响生图块；同一商品内的多个模板用「打乱后的结构顺序」
依次分配，保证前 4 个模板拿到 4 种不同结构，且同一商品重跑结果稳定。
"""

from __future__ import annotations

import random
from typing import Sequence

SKELETONS: tuple[str, ...] = ("S1", "S2", "S3", "S4")

SKELETON_LABELS: dict[str, str] = {
    "S1": "上下分栏",
    "S2": "左右分栏",
    "S3": "满版叠加",
    "S4": "贴边大卡",
}

# S1 信息带高度（占画布）。实际使用时还会按商品底边自适应下调，避免切商品。
BAND_RATIO: dict[str, float] = {"S1": 0.32, "S2": 0.0, "S3": 0.0, "S4": 0.0}
BAND_MIN_RATIO = 0.26
BAND_MAX_RATIO = 0.38

# 生图时给每个结构预留的构图区（英文，直接拼进生图提示词）。
SKELETON_SPACE: dict[str, str] = {
    "S1": (
        "the product occupies the right 62% of the upper 64% of the frame; keep the top-left "
        "area and bottom 36% as clean uncluttered background, with no props"
    ),
    "S2": (
        "the product is centred inside the left 58% of the frame, the right 42% is clean "
        "seamless background with nothing in it"
    ),
    "S3": (
        "the product is large and dominant, filling the central 58% of the frame while staying "
        "fully visible; reserve only the top 24% for a clean headline area and the bottom 10% "
        "for a subtle shadow"
    ),
    "S4": (
        "the product is centred with generous even margins on all four sides, the whole "
        "product fully visible and nothing else in the frame"
    ),
}

# 每个模板的信息样式：
# chips=图标短词卡 / pills=纯文字药丸 / cards=带缩略图的卡片 /
# circles=圆形细节 / callouts=编号列表 / none=只有标题。
CONTENT_STYLE: dict[str, str] = {
    "headline_hero": "none",
    "action_proof": "none",
    "icon_grid": "chips",
    "material_strip": "pills",
    "use_cases": "cards",
    "side_rail": "chips",
    "feature_cards": "cards",
    "feature_strip": "circles",
    "callout_ring": "callouts",
    "white_main": "none",
}

# 候选择优时给视觉模型的「结构适配」判据：没有这一条，它会按普通商品图
# 的标准挑一张好看的，却把排版需要的留白裁掉。
JUDGE_HINTS: dict[str, str] = {
    "S1": "the bottom ~35% of the frame must be clean empty floor for a text band",
    "S2": "the right ~40% of the frame must be clean seamless background for an info panel",
    "S3": "the complete product must be large and dominant in the center; keep only the top ~24% clear for the headline; no headline, lettering, inset photo or collage in the photo layer; typography is added separately during local composition",
    "S4": "the whole product must be visible with even margins so a rounded card crop keeps it intact",
}

# 每个结构最多展示几条内容（大字号优先：宁少勿小）。
MAX_ITEMS: dict[str, int] = {"S1": 4, "S2": 6, "S3": 4, "S4": 4}


# 本地影棚背景。每项是完整的 CSS background 值，可独立用于任一影棚版式。
STUDIO_BACKDROPS: dict[str, str] = {
    "porcelain_sweep": "radial-gradient(ellipse at 48% 28%, #fffdf8, transparent 66%), linear-gradient(165deg, #e9e1d4, #c7b9a6)",
    "charcoal_spotlight": "radial-gradient(ellipse at 34% 22%, #626969, #303638 54%, #161b20 94%)",
    "sage_cyclorama": "linear-gradient(163deg, transparent 66%, #73877b55 66.5%, transparent 88%), linear-gradient(130deg, #e2e9db, #98ad9e)",
    "sandstone_planes": "linear-gradient(148deg, #f1dfc8 42%, transparent 42.3%), linear-gradient(22deg, #bd9976 31%, #dbbe9b 31.4%)",
    "blue_hour": "radial-gradient(ellipse at 73% 15%, #d0e6f1 0%, transparent 56%), linear-gradient(155deg, #809cb3, #3e546c)",
    "plaster_ribs": "repeating-linear-gradient(90deg, #ffffff00 0%, #ffffff00 2.8%, #856d5f16 3.1%, #ffffff35 3.5%), linear-gradient(135deg, #f4e8e1, #cdaea0)",
    "lavender_arc": "radial-gradient(ellipse at 12% 100%, #b9afcb 49%, #e6e1ed 49.4%, #d4cce1 67%, #a39bb7 67.4%)",
    "ochre_fold": "conic-gradient(from 42deg at 73% 76%, #e4bb77, #bd814c, #d8a06a, #f5d8a6, #e4bb77)",
    "silver_bounce": "linear-gradient(115deg, #a4afb9 5%, #eff1f2 40%, #cdd4da 65%, #f5f6f7 100%)",
    "green_velvet": "linear-gradient(0deg, #243832 0%, transparent 35%), radial-gradient(ellipse at 70% 15%, #789688, #2d4942 68%, #1b302d)",
}

STUDIO_LAYOUTS: tuple[str, ...] = ("caption_below", "caption_right", "headline_above")
_STUDIO_LAYOUT_BY_SKELETON = dict(zip(SKELETONS, (*STUDIO_LAYOUTS, STUDIO_LAYOUTS[-1])))


def studio_layout(skeleton: str) -> str:
    return _STUDIO_LAYOUT_BY_SKELETON.get(str(skeleton or "").strip().upper(), STUDIO_LAYOUTS[0])


def studio_backdrop(seed: int) -> str:
    """同一商品及其 QC 重排稳定使用同一背景。"""
    choices = tuple(STUDIO_BACKDROPS)
    return choices[int(seed) % len(choices)]


def variant_order(seed: int) -> list[str]:
    """按商品种子打乱结构顺序；同一商品稳定，不同商品顺序不同。"""
    order = list(SKELETONS)
    random.Random(int(seed)).shuffle(order)
    return order


def pick_variant(template: str, order: Sequence[str], index: int) -> str:
    """给第 ``index`` 个模板分配结构；白底主图没有文字，固定 S1。"""
    if str(template or "") == "white_main":
        return "S1"
    if not order:
        return "S1"
    return str(order[int(index) % len(order)])


def skeleton_space(skeleton: str) -> str:
    return SKELETON_SPACE.get(str(skeleton or ""), "")


def judge_hint(skeleton: str) -> str:
    return JUDGE_HINTS.get(str(skeleton or ""), "")
