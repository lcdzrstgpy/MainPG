"""精选处理的多角度姿势计划。

问题：同一商品的多张营销图如果都用同一张白底参考图，生图模型会照抄姿势，
一批图看起来全是同一个角度。这里给每个输出位分配不同的摆放朝向，并明确要求模型
「重新摆放、不要照抄参考图」。

帽子/包/鞋/衣这类立体商品走单独一组朝向词（正向直立 / 右倾 / 对角 / 3/4 转角）：
实测模型不执行「改机位」类视角描述（任务 190 四张帽子全部照抄参考姿势），
也不能直接复用平面件的「横放 / 镜像（handle）」等工具向措辞。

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

# 立体件专用朝向：去掉工具向的「横放 / 镜像（handle）」，前 4 个位各拿一种。
VOLUMETRIC_POSES: dict[str, str] = {
    "vol_upright": "displayed upright in a straight-on front view",
    "vol_tilt_right": "tilted about 30 degrees clockwise, diagonal composition",
    "vol_diagonal": "laid diagonally from the lower-left to the upper-right",
    "vol_three_quarter": "three-quarter angle, rotated about 35 degrees toward the camera",
}

VOLUMETRIC_POSE_ORDER: tuple[str, ...] = (
    "vol_upright",
    "vol_tilt_right",
    "vol_diagonal",
    "vol_three_quarter",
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
    """粗判是否立体穿戴/箱包类商品（决定用不用专用朝向词）。"""
    haystack = " ".join(str(t or "") for t in texts).lower()
    for filler in _MARKETING_FILLERS:
        haystack = haystack.replace(filler, "")
    return any(hint in haystack for hint in _VOLUMETRIC_HINTS) or bool(
        _EN_VOLUMETRIC.search(haystack)
    )


def pose_for(index: int, *, volumetric: bool = False, enabled: bool = True) -> str:
    """按输出位分配姿势；立体件用专用朝向词，关闭多角度时统一正向。"""
    order = VOLUMETRIC_POSE_ORDER if volumetric else POSE_ORDER
    if not enabled:
        return order[0]
    return order[int(index) % len(order)]


def pose_rule(pose: str, *, set_count: int = 1) -> str:
    """拼进生图提示词的朝向约束。"""
    key = str(pose or "")
    text = VOLUMETRIC_POSES.get(key) or POSES.get(key, POSES["upright"])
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
