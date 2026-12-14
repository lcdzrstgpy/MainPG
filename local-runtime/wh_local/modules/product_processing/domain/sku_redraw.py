"""SKU 规格图 AI 重绘：分组规划与提示词（纯逻辑，不碰网络/磁盘）。

背景：店小秘要求「变种预览图必须 1:1 且最小边 ≥ 800」，而且买家看到的 SKU 缩略图里
不该出现中文卖点、尺寸标注、英文字母和数字。此前导出侧用「避让裁剪」救这些图，经常
裁不动或裁出来很难看。2026-12-14 用户拍板改成生图重绘，规则：

1. **只重绘检测不通过的规格图**（含中文 / 非 1:1 / 最小边 < 800）；判定干净且尺寸合格的
   原图保持不动，不花生图额度；
2. 一条链接最多重绘 :data:`MAX_REDRAW_PER_LINK` 张，同一张原图被多个变种共用只算 1 张
   （出图后按原图复用，不再重复付费）；
3. 只有 1 张不合格 → 单张整图重绘（不拼四宫格）；2~4 张 → 与同批次其它链接的剩余槽位
   拼成 4 格四宫格，一次生成后本地拆开分别复用；
4. 拼接后不足 4 格时，用「商品主图 / 其它可用的商品图」补格（补出来的格子出图后丢弃）；
   连补格图都凑不齐就不重绘这几张，回退原裁剪链路；
5. 生图失败 / 单格校验不通过（检出文字、四格重复）→ 该组回退原裁剪链路。

本模块只负责「谁和谁拼一组、每组下什么提示词、缓存键怎么算」，真正的取图、生图、
拆格、发布由 ``sku_redraw_service.SkuRedrawService`` 完成，便于纯函数单测。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Iterable, Sequence

# 提示词版本：改提示词/拆格规则必须升版本，否则旧图会一直命中磁盘缓存。
PROMPT_VERSION = "sku-redraw-20261214"

# 一条链接最多重绘几张（用户口径：同一批次一条链接不足 4 条按 4 宫格拼，超过 4 条的部分
# 回退原裁剪链路，避免一条链接吃掉整批生图额度）。
MAX_REDRAW_PER_LINK = 4

# 四宫格格子数。
GRID_CELL_COUNT = 4

KIND_GRID = "grid"
KIND_SINGLE = "single"


@dataclass(frozen=True)
class RedrawSlot:
    """一个「需要重绘」的规格图槽位：同一张原图被多个变种共用时只建一个槽位。"""

    draft_id: int
    variant_key: str
    image_url: str


@dataclass(frozen=True)
class RedrawLink:
    """一条链接（一个草稿）参与重绘的槽位，外加补格用的候选图。"""

    draft_id: int
    slots: tuple[RedrawSlot, ...]
    # 补格候选：商品主图排在最前，随后是其它可用的商品图（全部要求公网 http(s)）。
    filler_images: tuple[str, ...] = ()


@dataclass(frozen=True)
class RedrawCell:
    """四宫格中的一格：``slot`` 为空表示补格（出图后丢弃，只为凑满 4 格）。"""

    image_url: str
    slot: RedrawSlot | None = None


@dataclass(frozen=True)
class RedrawGroup:
    """一次生图调用对应的分组：``single`` 只有 1 格，``grid`` 恒为 4 格。"""

    kind: str
    cells: tuple[RedrawCell, ...]
    signature: str

    @property
    def slots(self) -> tuple[RedrawSlot, ...]:
        return tuple(cell.slot for cell in self.cells if cell.slot is not None)

    def slot_keys(self) -> set[tuple[int, str]]:
        return {(slot.draft_id, slot.variant_key) for slot in self.slots}


def dedupe_slots(slots: Iterable[RedrawSlot]) -> tuple[RedrawSlot, ...]:
    """按原图 URL 去重并截断到每链接上限，保持规格顺序稳定。

    同一张规格图被多个变种共用（尺码不同但图一样）时只保留第一个变种作为槽位；出图后
    由调用方按 URL 把结果复用给全部同图变种。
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
        if len(result) >= MAX_REDRAW_PER_LINK:
            break
    return tuple(result)


def _signature(kind: str, cells: Sequence[RedrawCell]) -> str:
    """分组缓存键：同一批次同样的图、同样的提示词只生一次图（跨预览/导出复用）。"""
    parts = [
        PROMPT_VERSION,
        kind,
        *[str(cell.image_url or "").strip() for cell in cells],
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _grid(cells: Sequence[RedrawCell]) -> RedrawGroup:
    return RedrawGroup(kind=KIND_GRID, cells=tuple(cells), signature=_signature(KIND_GRID, cells))


def _single(slot: RedrawSlot) -> RedrawGroup:
    cells = (RedrawCell(image_url=slot.image_url, slot=slot),)
    return RedrawGroup(kind=KIND_SINGLE, cells=cells, signature=_signature(KIND_SINGLE, cells))


def _filler_candidates(
    links_by_draft: dict[int, RedrawLink],
    slots: Sequence[RedrawSlot],
    used: set[str],
) -> list[str]:
    """为不足 4 格的尾组挑补格图：先各链接主图，再其它商品图，去重且不与已用图重复。"""
    candidates: list[str] = []
    seen = set(used)
    ordered_drafts: list[int] = []
    for slot in slots:
        if slot.draft_id not in ordered_drafts:
            ordered_drafts.append(slot.draft_id)
    for draft_id in ordered_drafts:
        link = links_by_draft.get(draft_id)
        if link is None:
            continue
        for url in link.filler_images:
            value = str(url or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            candidates.append(value)
    return candidates


def build_groups(
    links: Sequence[RedrawLink],
    *,
    max_groups: int,
) -> list[RedrawGroup]:
    """把各链接的「不合格规格图」编排成生图分组。

    - 单槽链接各自成一组 ``single``（用户口径：只有单 SKU 时只调一次且出整图）；
    - 2~4 槽链接的槽位进入公共池，按 4 个一组拼 ``grid``（允许跨链接混拼）；
    - 池尾不足 4 格时用补格图填满，补格图凑不齐则放弃尾组（回退裁剪）；
    - 组数硬上限 ``max_groups``（成本闸门），超出部分回退裁剪。
    """
    groups: list[RedrawGroup] = []
    pool: list[RedrawSlot] = []
    links_by_draft = {int(link.draft_id): link for link in links}
    for link in links:
        slots = dedupe_slots(link.slots)
        if not slots:
            continue
        if len(slots) == 1:
            groups.append(_single(slots[0]))
        else:
            pool.extend(slots)
    limit = max(0, int(max_groups))
    # 先按整 4 个切分公共池，保证跨链接配对优先，尾组再谈补格。
    while len(pool) >= GRID_CELL_COUNT:
        chunk = pool[:GRID_CELL_COUNT]
        pool = pool[GRID_CELL_COUNT:]
        groups.append(_grid([RedrawCell(image_url=slot.image_url, slot=slot) for slot in chunk]))
        if len(groups) >= limit:
            return groups[:limit]
    if pool:
        used = {slot.image_url for slot in pool}
        fillers = _filler_candidates(links_by_draft, pool, used)
        need = GRID_CELL_COUNT - len(pool)
        if len(fillers) >= need:
            cells = [RedrawCell(image_url=slot.image_url, slot=slot) for slot in pool]
            cells.extend(RedrawCell(image_url=url) for url in fillers[:need])
            groups.append(_grid(cells))
    return groups[:limit]


def build_grid_prompt() -> str:
    """四宫格提示词：逐格锚定参考图、纯白底、全图禁止任何文字。"""
    return (
        "生成一张 2×2 四宫格电商商品图，用于店铺 SKU 变体缩略图。\n"
        "布局要求：\n"
        "- 画布为纯白色 #FFFFFF，四个格子大小完全一致，严格按「左上、右上、左下、右下」排列；\n"
        "- 格子之间只留 8~16 像素的纯白细缝，不要画任何分隔线、边框、阴影框、圆角卡片底；\n"
        "- 每格只画一件商品：第 1 格必须严格使用参考图 1 中的商品，第 2 格用参考图 2，"
        "第 3 格用参考图 3，第 4 格用参考图 4；外观、颜色、材质、结构、细节必须与对应参考图一致，"
        "不得交换、不得合并、不得新增其它款式；\n"
        "- 每格商品完整、居中、不裁切，约占该格画面的 75%~85%，纯白或极浅灰背景，"
        "柔和均匀布光，允许极轻的接地阴影。\n"
        "禁止项（非常重要）：\n"
        "- 全图禁止出现任何文字：禁止中文、英文、数字、字母、尺码标注（如 S/M/L/XL）、"
        "卖点排版、价格、水印、logo 文字、平台角标、箭头、标注线、刻度；\n"
        "- 参考图上的文字一律不要画；无法删除时宁可留白，也不要写新字；\n"
        "- 四格商品必须互不相同、互不重复，禁止复制同一格画面。"
    )


def build_single_prompt() -> str:
    """单张整图提示词：只出一件商品，正方形构图，无任何文字。"""
    return (
        "生成一张电商商品图，用于店铺 SKU 变体缩略图。\n"
        "画面要求：\n"
        "- 严格使用参考图中的商品：外观、颜色、材质、结构、细节必须完全一致，不得换款、不得改色；\n"
        "- 商品完整、居中、不裁切，占画面 75%~85%，纯白背景，柔和均匀布光，允许极轻的接地阴影；\n"
        "- 正方形构图，画面干净，不要拼贴、不要分格、不要多个角度。\n"
        "禁止项（非常重要）：\n"
        "- 禁止出现任何文字：中文、英文、数字、字母、尺码标注、卖点排版、价格、水印、"
        "logo 文字、平台角标、箭头、标注线、刻度；参考图上的文字一律不要画，宁可留白。"
    )
