"""精选处理的多角度姿势计划。

问题：同一商品的多张营销图如果都用同一张竖直白底参考，生图模型会照抄姿势，
一批图看起来全是同一个角度。这里给每个输出位分配不同的朝向，并明确要求模型
「重新摆放、不要照抄参考图」。

白底主图不参与轮换，固定正向直立（listing 主图的常规要求）。
"""

from __future__ import annotations

import re

POSES: dict[str, str] = {
    "upright": "standing upright, straight-on front view",
    "tilt_right": "tilted about 30 degrees clockwise, diagonal composition",
    "diagonal": "laid diagonally from the lower-left to the upper-right",
    "horizontal": "lying horizontally across the frame",
    "three_quarter": "three-quarter angle, rotated about 35 degrees toward the camera",
    "mirror": "mirrored orientation with the handle on the left",
}

# 前 4 个位先覆盖差异最大的四种朝向；超过 4 个再轮换。
POSE_ORDER: tuple[str, ...] = (
    "upright",
    "tilt_right",
    "diagonal",
    "horizontal",
    "three_quarter",
    "mirror",
)


def pose_for(index: int, *, enabled: bool = True) -> str:
    """按输出位分配姿势；关闭多角度时统一正向。"""
    if not enabled:
        return "upright"
    return POSE_ORDER[int(index) % len(POSE_ORDER)]


def pose_rule(pose: str, *, set_count: int = 1) -> str:
    """拼进生图提示词的朝向约束（视点 key 走 viewpoint_rule）。"""
    if str(pose or "") in VIEWPOINTS:
        return viewpoint_rule(str(pose))
    text = POSES.get(str(pose or ""), POSES["upright"])
    count = max(1, int(set_count or 1))
    if count > 1:
        return (
            f"All {count} pieces of the set must be arranged together in this orientation: "
            f"{text}. Re-stage them even if the reference images show a different pose; "
            "do not merge pieces, do not omit any."
        )
    return (
        f"The product must be staged in this orientation: {text}. "
        "Re-stage it even if the reference image shows a different pose."
    )


# ── 视点轮换（立体商品：帽子/包/鞋/衣/盔）───────────────────────────────
# 平面旋转（tilt/diagonal）对扁平工具有效；对帽子这类立体件，转 30° 还是同一个面
# 朝镜头，必须换机位（正/侧/背/俯/三分之四）。
VIEWPOINTS: dict[str, str] = {
    "front": "straight-on front view, camera level with the product centre",
    # 键名避开 POSES.three_quarter：pose_rule 先查 VIEWPOINTS，同名会把平面商品
    # 的 3/4 转角姿势误路由成视点规则。
    "cam_three_quarter": "three-quarter view: camera moved 40 degrees to the product's left and slightly above",
    "side": "full side profile: camera at 90 degrees to the product, the front panel facing the frame edge",
    "top": "top-down view: camera directly above, looking straight down at the product",
    "back": "rear view: camera behind the product, showing the back panel",
    "low_detail": "slightly low close-up on the front panel and brim junction",
}

VIEWPOINT_ORDER: tuple[str, ...] = (
    "front",
    "cam_three_quarter",
    "side",
    "top",
    "back",
    "low_detail",
)

# 中文按字面命中（先剔除营销词）；英文走整词匹配，避免 hat 误命中 that/hatchet、
# cap 误命中 capacitor 这类子串误判。
_EN_VOLUMETRIC = re.compile(
    r"\b(cap|hat|beanie|helmet|bag|backpack|tote|luggage|shoe|sneaker|boot|sandal|"
    r"jacket|coat|shirt|dress|hoodie|wearable)\b",
    re.IGNORECASE,
)
_VOLUMETRIC_HINTS = ("帽", "包", "头盔", "鞋", "衣")
_MARKETING_FILLERS = ("包邮", "包换", "包退", "包赔")


def looks_volumetric(*texts: str) -> bool:
    """粗判是否立体穿戴/箱包类商品（决定用视点轮换还是平面旋转）。"""
    haystack = " ".join(str(t or "") for t in texts).lower()
    for filler in _MARKETING_FILLERS:
        haystack = haystack.replace(filler, "")
    return any(hint in haystack for hint in _VOLUMETRIC_HINTS) or bool(
        _EN_VOLUMETRIC.search(haystack)
    )


def viewpoint_for(index: int, *, enabled: bool = True) -> str:
    if not enabled:
        return "front"
    return VIEWPOINT_ORDER[int(index) % len(VIEWPOINT_ORDER)]


def viewpoint_rule(viewpoint: str) -> str:
    text = VIEWPOINTS.get(str(viewpoint or ""), VIEWPOINTS["front"])
    return (
        f"CAMERA VIEWPOINT: {text}. Re-stage the product from this viewpoint instead of copying "
        "the reference orientation — the product's construction, colours, materials and part "
        "count must stay identical; only the camera position changes."
    )
