"""SKU 规格图 AI 重绘：分组规划与提示词（纯逻辑，不碰网络/磁盘）。

背景：店小秘要求「变种预览图必须 1:1 且最小边 ≥ 800」，而且买家看到的 SKU 缩略图里
不该出现中文卖点、尺寸标注、英文字母和数字。此前导出侧用「避让裁剪」救这些图，经常
裁不动或裁出来很难看。2026-12-14 用户拍板改成生图重绘，规则：

1. **只重绘检测不通过的规格图**（含中文 / 非 1:1 / 最小边 < 800）；判定干净且尺寸合格的
   原图保持不动，不花生图额度；
2. 同一张原图被多个变种共用只算 1 张（出图后按原图复用，不再重复付费）；单条链接不再
   限制张数——有多少需要重绘的 SKU 图就拆成多少个 4 宫格组（2026-12-23 用户口径：
   超过 4 张的部分也要重绘，而不是回退裁剪）；
3. **一律按 4 宫格出图**：单张、或整合（对 4 求余）后不足 4 张，都用 4 宫格；
   不足的格子留白（纯白空白格，不画任何商品），出图后只取有商品的格子，空白格丢弃；
4. 处理前按「每重做 4 张 SKU 图 = 1 组」提示用户额外计费
   :data:`CREDITS_PER_GROUP` 积分（不足 4 张也按 1 组算），组数随重绘张数无限增长；
5. 生图失败 / 有商品的格子校验不通过（检出文字、格子重复）→ 该组回退原裁剪链路；
6. 整任务仍有 ``max_groups`` 成本闸门（见 ``sku_redraw_service``），超出部分才回退裁剪。

本模块只负责「谁和谁拼一组、每组下什么提示词、缓存键怎么算」，真正的取图、生图、
拆格、发布由 ``sku_redraw_service.SkuRedrawService`` 完成，便于纯函数单测。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Iterable, Sequence

# 提示词版本：改提示词/拆格规则必须升版本，否则旧图会一直命中磁盘缓存。
PROMPT_VERSION = "sku-redraw-grid-20261214"

# 一条链接的重绘张数不再设硬上限（2026-12-23 用户口径：超过 4 张的部分也要重绘，
# 按 4 个一组无限分组，组数×2 积分）；整任务级的成本闸门见 sku_redraw_service 的
# DEFAULT_MAX_GROUPS_PER_TASK。保留该常量仅用于旧调用方的兼容展示。
MAX_REDRAW_PER_LINK = 0

# 四宫格格子数。
GRID_CELL_COUNT = 4

# 每重做 4 张 SKU 图（一组四宫格）额外计费的积分。
CREDITS_PER_GROUP = 2


@dataclass(frozen=True)
class RedrawSlot:
    """一个「需要重绘」的规格图槽位：同一张原图被多个变种共用时只建一个槽位。"""

    draft_id: int
    variant_key: str
    image_url: str


@dataclass(frozen=True)
class RedrawLink:
    """一条链接（一个草稿）参与重绘的槽位。"""

    draft_id: int
    slots: tuple[RedrawSlot, ...]


@dataclass(frozen=True)
class RedrawCell:
    """四宫格中的一格：``image_url`` 为空表示留白，出图后该格直接丢弃。"""

    image_url: str
    slot: RedrawSlot | None = None

    @property
    def blank(self) -> bool:
        return not self.image_url


@dataclass(frozen=True)
class RedrawGroup:
    """一次生图调用对应的分组：恒为 4 格，不足的格留白。"""

    cells: tuple[RedrawCell, ...]
    signature: str

    @property
    def slots(self) -> tuple[RedrawSlot, ...]:
        return tuple(cell.slot for cell in self.cells if cell.slot is not None)

    @property
    def filled_cells(self) -> tuple[RedrawCell, ...]:
        return tuple(cell for cell in self.cells if not cell.blank)

    def slot_keys(self) -> set[tuple[int, str]]:
        return {(slot.draft_id, slot.variant_key) for slot in self.slots}


def dedupe_slots(slots: Iterable[RedrawSlot]) -> tuple[RedrawSlot, ...]:
    """按原图 URL 去重，保持规格顺序稳定（不截断张数）。

    同一张规格图被多个变种共用（尺码不同但图一样）时只保留第一个变种作为槽位；出图后
    由调用方按 URL 把结果复用给全部同图变种。单链接不设张数上限，整任务成本闸门由
    ``sku_redraw_service`` 的 ``max_groups_per_task`` 控制。
    """
    seen: set[str] = set()
    result: list[RedrawSlot] = []
    for slot in slots:
        url = str(slot.image_url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(
            RedrawSlot(
                draft_id=int(slot.draft_id),
                variant_key=str(slot.variant_key),
                image_url=url,
            )
        )
    return tuple(result)


def _signature(cells: Sequence[RedrawCell]) -> str:
    """分组缓存键：同样的图、同样的顺序、同样的留白格只生一次图（跨预览/导出复用）。"""
    parts = [
        PROMPT_VERSION,
        *[str(cell.image_url or "").strip() for cell in cells],
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _grid(cells: Sequence[RedrawCell]) -> RedrawGroup:
    """补足 4 格（不足留白）并算出缓存键。"""
    padded = list(cells[:GRID_CELL_COUNT])
    padded.extend(RedrawCell(image_url="") for _ in range(GRID_CELL_COUNT - len(padded)))
    return RedrawGroup(cells=tuple(padded), signature=_signature(padded))


def build_groups(
    links: Sequence[RedrawLink],
    *,
    max_groups: int,
) -> list[RedrawGroup]:
    """把各链接的「不合格规格图」编排成生图分组。

    - 所有链接的槽位进入公共池，按 4 个一组拼 ``grid``（允许跨链接混拼），这样单张、
      2~3 张的链接也能和别人拼满一组，不会各自浪费一次生图；
    - 池尾不足 4 格时留白补齐（用户口径：不足区域留白，不再用商品主图补格）；
    - 组数硬上限 ``max_groups``（成本闸门），超出部分回退裁剪。
    """
    pool: list[RedrawSlot] = []
    for link in links:
        pool.extend(dedupe_slots(link.slots))
    limit = max(0, int(max_groups))
    groups: list[RedrawGroup] = []
    for start in range(0, len(pool), GRID_CELL_COUNT):
        if len(groups) >= limit:
            break
        chunk = pool[start : start + GRID_CELL_COUNT]
        groups.append(
            _grid([RedrawCell(image_url=slot.image_url, slot=slot) for slot in chunk])
        )
    return groups


def summarize(links: Sequence[RedrawLink]) -> dict[str, int]:
    """本批次的出图规模：SKU 图张数、组数（每 4 张一组）与额外积分。"""
    sku_images = sum(len(dedupe_slots(link.slots)) for link in links)
    groups = (sku_images + GRID_CELL_COUNT - 1) // GRID_CELL_COUNT
    return {
        "sku_images": sku_images,
        "groups": groups,
        "credits": groups * CREDITS_PER_GROUP,
    }


def build_grid_prompt(filled_count: int) -> str:
    """四宫格提示词：逐格锚定参考图、纯白底、全图禁止任何文字，不足的格必须留白。"""
    count = min(max(int(filled_count), 1), GRID_CELL_COUNT)
    blank = GRID_CELL_COUNT - count
    positions = "、".join(("左上", "右上", "左下", "右下")[:count])
    lines = [
        "生成一张 2×2 四宫格电商商品图，用于店铺 SKU 变体缩略图。",
        "布局要求：",
        "- 画布为纯白色 #FFFFFF，四个格子大小完全一致，严格按「左上、右上、左下、右下」排列；",
        "- 格子之间只留 8~16 像素的纯白细缝，不要画任何分隔线、边框、阴影框、圆角卡片底；",
        f"- 本次只有 {count} 件商品，只允许画在 {positions} 这些格子里：按「第 1 格用参考图 1、"
        "第 2 格用参考图 2」依次对应，外观、颜色、材质、结构、细节必须与对应参考图一致，"
        "不得交换、不得合并、不得新增其它款式；",
    ]
    if blank > 0:
        rest = "、".join(("左上", "右上", "左下", "右下")[count:])
        lines.append(
            f"- 其余 {blank} 格（{rest}）必须保持纯白空白：不画任何商品、不画占位框、"
            "不画虚影、不画装饰、不画文字，也不要为了填满而重复其它格子的商品；"
        )
    lines.extend(
        [
            "- 每件商品完整、居中、不裁切，约占该格画面的 75%~85%，纯白或极浅灰背景，"
            "柔和均匀布光，允许极轻的接地阴影。",
            "禁止项（非常重要）：",
            "- 全图禁止出现任何文字：禁止中文、英文、数字、字母、尺码标注（如 S/M/L/XL）、"
            "卖点排版、价格、水印、logo 文字、平台角标、箭头、标注线、刻度；",
            "- 参考图上的文字一律不要画；无法删除时宁可留白，也不要写新字；",
            "- 有商品的格子必须互不相同、互不重复，禁止复制同一格画面。",
        ]
    )
    return "\n".join(lines)
