"""精选处理生图配额：一个商品最多 N 张图（成本硬上限）。

背景（2026-12-05 用户口径）：精选处理按张计费，一张约 ¥0.015，用户要求一个商品
最多 ¥0.30 左右 → 20 张。但生图入口是分散的：版式 hero、细节微距块、套装场景
升级、白底主图、逐件白底、自动详情图、人物使用图……任何一条路径失控都会把单商品
成本顶上去。

这里用一个「任务 + 商品级」配额对象统一记账：
- 每个商品在一次任务执行中独享一份配额；
- 每次真正发出生图请求前先 ``try_reserve()`` 占一个名额；
- 请求失败 / 返回空图（没产生费用）就 ``release()`` 退回；
- 名额用完抛 ``ImageBudgetExhausted``，由各调用点既有的降级分支兜住
  （少一张候选 / 少一个细节块，而不是整张图不出）。

只按「成功产出的图」计数：参考图下载、OCR、视觉终检、文案等调用不占名额。
"""

from __future__ import annotations

import threading
import time

# 单张图的历史成本估算；2026-12-10 用户确认上限20张/商品。
IMAGE_UNIT_YUAN = 0.015
# 一个商品（一次精选任务）最多生成多少张图。
MARKETING_IMAGE_BUDGET = 20
# 仅单品批量精选：正常接口情况下的最低非空产图目标（不是额外预算）。
SINGLE_MARKETING_IMAGE_TARGET = 14
# 前端「单独重生这一张」入口：一张版式图最多 2 候选 + 4–8 个细节块。
SINGLE_IMAGE_BUDGET = 8


class ImageBudgetExhausted(RuntimeError):
    """本商品生图名额已用完——调用方按「这块没图」降级，不要重试。"""


class ImageBudget:
    """线程安全的商品总配额，root 与所有 scope 共用一把锁。

    始终保持 ``used + sum(各 scope 未用保护额) <= total``。root 只花自由额，
    scope 先花自己的保护额，再花自由额；各自只允许退回自己的已用名额。
    """

    def __init__(self, total: int = MARKETING_IMAGE_BUDGET) -> None:
        self.total = max(1, int(total))
        self._used = 0
        self._direct_used = 0
        self._scopes: dict[str, ImageBudgetScope] = {}
        self._lock = threading.Lock()

    def _free_locked(self) -> int:
        return self.total - self._used - sum(scope._protected for scope in self._scopes.values())

    def _scope_locked(self, key: str) -> ImageBudgetScope:
        scope = self._scopes.get(key)
        if scope is None:
            scope = ImageBudgetScope(self)
            self._scopes[key] = scope
        return scope

    def protect(self, key: str, slots: int) -> None:
        """设置该 key 的剩余保护额（非累加），不足时截断到当前可分配额。

        不挤占已用额度或其他 key 的保护额。已花掉的保护额仍可在失败时退回；
        要放弃这些退款的保护属性，应调用 ``unprotect``。
        """
        slots = max(0, int(slots))
        with self._lock:
            scope = self._scope_locked(key)
            scope._protected = min(slots, self._free_locked() + scope._protected)

    def scope(self, key: str) -> ImageBudgetScope:
        """取得共享同一份 key 账本的生图预算视图，可在多个线程间复用。"""
        with self._lock:
            return self._scope_locked(key)

    def unprotect(self, key: str) -> None:
        """释放未用保护额；其在途请求之后退款也只归还自由额，不复活保护。"""
        with self._lock:
            scope = self._scopes.get(key)
            if scope is not None:
                scope._protected = 0
                scope._protected_used = 0

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return self._free_locked()

    def try_reserve(self) -> bool:
        """占一个自由名额；其他 scope 的保护额不可用，已满返回 False。"""
        with self._lock:
            if self._free_locked() <= 0:
                return False
            self._used += 1
            self._direct_used += 1
            return True

    def release(self) -> None:
        """退回 root 自己的名额，不误退 scope 的在途或已成功请求。"""
        with self._lock:
            if self._direct_used > 0:
                self._direct_used -= 1
                self._used -= 1

    def note(self) -> str:
        """留痕用：``budget:12/13≈¥0.24``。"""
        used = self.used
        return f"budget:{used}/{self.total}≈{used * IMAGE_UNIT_YUAN:.2f}"


class ImageBudgetScope:
    """按 key 隔离退款的预算视图，total 为商品硬上限，used 为本 key 用量。

    旧接口不返回请求令牌，无法辨认并发乱序退款对应哪次占额，因此采用保守账本：
    只要本 key 还有已花保护额，退款就优先恢复保护额，绝不先放入公共池。
    这可能短暂多保护、少共享，但每次退款只恢复一个名额，总量始终守恒。
    调用方仍须遵守每次成功占额至多退款一次，成功产图不退款。
    """

    def __init__(self, root: ImageBudget) -> None:
        self._root = root
        self._used = 0
        self._protected = 0
        self._protected_used = 0

    @property
    def total(self) -> int:
        return self._root.total

    @property
    def used(self) -> int:
        with self._root._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._root._lock:
            return self._root._free_locked() + self._protected

    def try_reserve(self) -> bool:
        with self._root._lock:
            if self._protected > 0:
                self._protected -= 1
                self._protected_used += 1
            elif self._root._free_locked() <= 0:
                return False
            self._used += 1
            self._root._used += 1
            return True

    def release(self) -> None:
        with self._root._lock:
            if self._used <= 0:
                return
            self._used -= 1
            self._root._used -= 1
            if self._protected_used > 0:
                self._protected_used -= 1
                self._protected += 1

    def note(self) -> str:
        used = self.used
        return f"budget:{used}/{self.total}≈{used * IMAGE_UNIT_YUAN:.2f}"


_BudgetKey = tuple[int, int]
_REGISTRY: dict[_BudgetKey, tuple[ImageBudget, float]] = {}
_REGISTRY_LOCK = threading.Lock()
_REGISTRY_TTL_SECONDS = 6 * 3600.0
_REGISTRY_MAX_ENTRIES = 512


def _prune_locked(now: float) -> None:
    if len(_REGISTRY) < _REGISTRY_MAX_ENTRIES:
        return
    stale = [
        key
        for key, (_budget, created) in _REGISTRY.items()
        if now - created > _REGISTRY_TTL_SECONDS
    ]
    for key in stale:
        _REGISTRY.pop(key, None)


def _budget_key(task_id: int, product_draft_id: int) -> _BudgetKey:
    return int(task_id), int(product_draft_id)


def budget_for(
    task_id: int,
    product_draft_id: int,
    total: int = MARKETING_IMAGE_BUDGET,
) -> ImageBudget:
    """取（或建）该任务中该商品独享的生图配额。

    精选出图与紧随其后的自动详情图按同一个 ``task_id + product_draft_id`` 注册，
    同一批其他商品使用各自独立的配额。
    """
    key = _budget_key(task_id, product_draft_id)
    now = time.time()
    with _REGISTRY_LOCK:
        _prune_locked(now)
        entry = _REGISTRY.get(key)
        if entry is None:
            budget = ImageBudget(total)
            _REGISTRY[key] = (budget, now)
            return budget
        return entry[0]


def peek_budget(
    task_id: int | None, product_draft_id: int | None
) -> ImageBudget | None:
    """只取已存在的商品配额，不新建——详情图共用入口用。"""
    if task_id is None or product_draft_id is None:
        return None
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(_budget_key(task_id, product_draft_id))
        return entry[0] if entry else None


def reset_budget(task_id: int, product_draft_ids: list[int] | tuple[int, ...]) -> None:
    """任务开跑时清理本轮商品配额；未清理的旧条目会在 6 小时后被裁剪。"""
    keys = {_budget_key(task_id, product_draft_id) for product_draft_id in product_draft_ids}
    with _REGISTRY_LOCK:
        for key in keys:
            _REGISTRY.pop(key, None)
