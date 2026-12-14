"""规格原图「避让中文的最大正方形裁剪」几何计算。

店小秘「变种预览图」列强制 1:1 且最小边 ≥ 800，而 1688 规格原图常是 3:4 竖图，并把
中文卖点压在底边或角上。导出的兜底做法是「白底补方 + 放大」，图能过审但左右多出白边；
更好的做法是在不含中文的区域里找一个尽量大的正方形裁出来，既保留商品主体，又避开中文。

本模块只做纯几何（无 PIL / OCR 依赖），便于单测与在导出链路里低成本调用：

- 中文框先做「膨胀」：OCR 框只覆盖笔画，紧贴切割会把半截字/贴图边缘留在图上，
  按框高与框宽各外扩一定比例，把整行文字与常见的中文贴图一起让开；
- 按边长从大到小枚举「贴左 / 贴右 / 居中」三种横向落位，逐一判定是否与任一中文框
  相交；第一个不相交的候选就是该边长的最优位置（越大越好、优先贴近左边界）；
- 最大合法边长达不到「原图短边 × 阈值」时放弃裁剪（返回 ``None``）——勉强裁出来会
  把商品主体切掉一大块，宁可回退主图。

坐标一律使用原图像素，调用方负责把 OCR 的缩放坐标换算回原图尺寸。
"""
from __future__ import annotations

from typing import Sequence

Box = tuple[int, int, int, int]

# 边长只允许取「原图短边」的整数分之一：同一链接的多个变种因此落在同一缩放比例上，
# 裁完再放大到 800×800 时商品在画面里的占比一致，不会一条链接里有的变种大、有的小。
SIZE_LADDER_DIVISORS = (1, 2, 3)

# 最大合法边长低于「短边 × 该比例」时没必要裁：裁掉半个商品不如直接用主图。
MIN_KEEP_RATIO = 0.55


def _overlap(first: Box, second: Box) -> bool:
    return not (
        first[2] <= second[0]
        or second[2] <= first[0]
        or first[3] <= second[1]
        or second[3] <= first[1]
    )


def inflate_boxes(
    boxes: Sequence[Box], *, pad_x_ratio: float = 0.35, pad_y_ratio: float = 0.25
) -> list[Box]:
    """按各自宽高外扩中文框，把整行文字与其贴图边缘一起让开。"""
    inflated: list[Box] = []
    for box in boxes:
        try:
            x0, y0, x1, y1 = (int(value) for value in box)
        except (TypeError, ValueError):
            continue
        if x1 <= x0 or y1 <= y0:
            continue
        pad_x = max(4, int((x1 - x0) * pad_x_ratio))
        pad_y = max(4, int((y1 - y0) * pad_y_ratio))
        inflated.append((x0 - pad_x, y0 - pad_y, x1 + pad_x, y1 + pad_y))
    return inflated


def _candidate_starts(limit: int, size: int, spans: Sequence[tuple[int, int]]) -> list[int]:
    """正方形在某个轴上的候选起点（去重排序）。

    只有「贴边 / 居中」三个位置远远不够：上下各有一条中文带时（上排卖点 + 底部
    卖点小图），可用高度往往只有原图的六成多，任何贴顶/居中/贴底的落位都会压到
    其中一条带子，于是整张图放弃裁剪。空正方形的极限位置一定贴着某条文字框的
    边或图像边界，因此把每条框的「框后」「框前」也作为候选起点，才能找到真正
    可用的最大正方形。
    """
    starts = {0, limit, limit // 2}
    for start, end in spans:
        starts.add(end)
        starts.add(start - size)
    return [start for start in sorted(starts) if 0 <= start <= limit]


def find_text_free_square(
    width: int,
    height: int,
    boxes: Sequence[Box],
    *,
    min_keep_ratio: float = MIN_KEEP_RATIO,
    ladder_divisors: Sequence[int] = SIZE_LADDER_DIVISORS,
) -> Box | None:
    """找出不含中文框的最大正方形，返回原图像素框 ``(x0, y0, x1, y1)``。

    找不到满足 ``min_keep_ratio`` 的区域时返回 ``None``（调用方回退主图）。
    """
    try:
        width = int(width)
        height = int(height)
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    inflated = inflate_boxes(boxes)
    if not inflated:
        return None
    short_side = min(width, height)
    minimum = max(1, int(short_side * max(0.0, min(1.0, float(min_keep_ratio)))))

    # 候选边长：整分位与 0.9 档只作为「优先尝试」的顺序，真正能不能用取决于是否
    # 存在不相交落位。整分位粒度太粗（1000 方图只有 1000/500/333/900），而中文带常
    # 贴着底部占 20%，可用高度约 800 —— 既小于 900 又被 1000 挡住，只能放弃裁剪。
    # 因此在档位都失败后，二分出「仍能满足最小保留比例」的最大可用边长，把这块
    # 空间用起来（同链接统一缩放在调用方按参考短边完成，与边长取值无关）。
    ladder: list[int] = []
    for divisor in sorted({int(value) for value in ladder_divisors if int(value) > 0}):
        ladder.append(short_side // divisor)
    ladder.append(int(short_side * 0.9))
    for size in dict.fromkeys(value for value in ladder if value > 0):
        if size < minimum:
            continue
        windows = _free_windows(width, height, size, inflated)
        if not windows:
            continue
        # 同样大的正方形里优先离画面中心最近，其次靠上、靠左：贴左/贴顶的落位常把
        # 主体切掉一半（例如中文全在左侧时贴右，中文在上下时贴中间）。
        start_x, start_y = _pick_window(windows, size, width, height)
        return (start_x, start_y, start_x + size, start_y + size)

    best = _largest_free_size(width, height, inflated, minimum)
    if best <= 0:
        return None
    windows = _free_windows(width, height, best, inflated)
    if not windows:
        return None
    start_x, start_y = _pick_window(windows, best, width, height)
    return (start_x, start_y, start_x + best, start_y + best)


def _pick_window(
    windows: Sequence[tuple[int, int]], size: int, width: int, height: int
) -> tuple[int, int]:
    """在等大落位里挑一个：离画面中心最近，距离相同则靠上、靠左。"""
    center_x = width / 2.0
    center_y = height / 2.0
    return min(
        windows,
        key=lambda item: (
            abs(item[0] + size / 2.0 - center_x) + abs(item[1] + size / 2.0 - center_y),
            item[1],
            item[0],
        ),
    )


def _largest_free_size(
    width: int, height: int, inflated: Sequence[Box], minimum: int
) -> int:
    """二分出「至少存在一个无文字落位」的最大边长，低于 ``minimum`` 时返回 0。

    可行性随边长单调不增（大正方形落位集合包含于小正方形），因此可以二分。
    """
    low, high = int(minimum), int(min(width, height))
    best = 0
    while low <= high:
        mid = (low + high) // 2
        if _free_windows(width, height, mid, inflated):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def _free_windows(width: int, height: int, size: int, inflated: Sequence[Box]) -> list[tuple[int, int]]:
    """枚举该边长下所有不与中文框相交的落位。"""
    if size <= 0 or size > width or size > height:
        return []
    result: list[tuple[int, int]] = []
    # 纵向同样试「贴顶 / 贴底 / 居中」，并补上每条框的上下沿（见 _candidate_starts）。
    for top in _candidate_starts(height - size, size, [(box[1], box[3]) for box in inflated]):
        candidate_rows: list[Box] = []
        for box in inflated:
            if box[3] <= top or box[1] >= top + size:
                continue
            candidate_rows.append(box)
        for left in _candidate_starts(width - size, size, [(box[0], box[2]) for box in inflated]):
            window = (left, top, left + size, top + size)
            if not any(_overlap(window, box) for box in candidate_rows):
                # 不 break：同一行可能有多个可用落位，交给 _pick_window 按「离中心最近」
                # 挑选，否则永远只会取最靠左的那个，把右侧主体切掉。
                result.append((left, top))
    return result


def crop_scale_reference(short_side: int, chosen_size: int) -> float:
    """规范化到 800 时的缩放系数：同链接统一用最小比例，保证商品占比一致。"""
    try:
        short_side = int(short_side)
        chosen_size = int(chosen_size)
    except (TypeError, ValueError):
        return 0.0
    if short_side <= 0 or chosen_size <= 0:
        return 0.0
    return chosen_size / float(short_side)
