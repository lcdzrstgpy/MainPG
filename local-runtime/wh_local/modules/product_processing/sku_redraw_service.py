"""SKU 规格图 AI 重绘的执行器：一次生图 → 拆格 → 校验 → 缓存 / 发布。

与 ``domain/sku_redraw.py`` 的分工：那边只决定「谁和谁拼一组、下什么提示词、缓存键」，
这里负责真正取图生图、拆四宫格、逐格质检、落盘缓存和发布公网 URL。

缓存按「参考图 URL 顺序 + 提示词版本」哈希落盘，因此：
- 预检页打开时的生成结果，导出时直接复用，不会二次付费；
- 同一批次重复导出、重开预检页都不会重新生成；
- 失败结论也落盘（带 TTL），避免每次预览都去撞同一个坏提示词/坏参考图。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from .domain import sku_redraw
from .domain.sku_availability import MIN_SKU_IMAGE_SIZE

try:  # Pillow 是可选依赖：缺了只影响重绘，不影响其它链路
    from PIL import Image
except ImportError:  # pragma: no cover - 无 Pillow 环境
    Image = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 生成尺寸：四宫格每格 ≥900px 才能干净缩到 800×800；各 provider 都接受像素串。
REDRAW_IMAGE_SIZE = "2048x2048"
# 重绘成品统一 800×800（店小秘变种图下限），质量与四宫格拆分保持一致。
REDRAW_JPEG_QUALITY = 94
# 失败标记 TTL：过期后允许重试（上游抖动/额度恢复后用户重开预检页即可再生成）。
FAILED_CACHE_TTL_SECONDS = 6 * 3600.0
# 同一次任务最多发起多少次重绘（成本闸门，按 4 格一组估算）。
DEFAULT_MAX_GROUPS_PER_TASK = 20


@dataclass(frozen=True)
class RedrawOutcome:
    """一组重绘的结果：``panels`` 只包含真实槽位（留白格出图已丢弃）。"""

    panels: dict[tuple[int, str], bytes]
    reason: str = ""
    from_cache: bool = False


def _slot_key(slot: sku_redraw.RedrawSlot) -> tuple[int, str]:
    return (int(slot.draft_id), str(slot.variant_key))


class SkuRedrawService:
    """把「检测不通过的规格图」重绘成无文字的 800×800 方图。"""

    def __init__(
        self,
        *,
        cache_root: Path,
        media_provider: Callable[[], Any] | None,
        publisher: Callable[[bytes, str, str], str] | None = None,
        inspector: Callable[[bytes], Mapping[str, Any] | None] | None = None,
        max_groups_per_task: int = DEFAULT_MAX_GROUPS_PER_TASK,
        max_workers: int = 3,
    ) -> None:
        self._cache_root = Path(cache_root)
        self._cache_root.mkdir(parents=True, exist_ok=True)
        self._media_provider = media_provider
        self._publisher = publisher
        self._inspector = inspector
        self.max_groups_per_task = max(1, int(max_groups_per_task))
        self._max_workers = max(1, int(max_workers))
        self._budget_lock = threading.Lock()
        self._budget: dict[str, int] = {}
        self._lock_guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._cache_index_lock = threading.Lock()
        self._cache_index: tuple[tuple[tuple[str, int], ...], dict[int, tuple[Path, ...]]] | None = None

    # ------------------------------------------------------------------ 规划
    def plan(
        self,
        links: Sequence[sku_redraw.RedrawLink],
        *,
        budget_key: str,
    ) -> list[sku_redraw.RedrawGroup]:
        """按「本任务剩余生图额度」规划分组。"""
        remaining = self._remaining_budget(budget_key)
        if remaining <= 0:
            return []
        return sku_redraw.build_groups(links, max_groups=remaining)

    # ------------------------------------------------------------------ 对外
    def redraw(
        self,
        links: Sequence[sku_redraw.RedrawLink],
        *,
        workspace_id: str,
        budget_key: str,
        publish: bool = True,
        timeout_seconds: float | None = None,
    ) -> dict[tuple[int, str], str]:
        """重绘并发布，返回 ``{(draft_id, variant_key): 公网 URL}``。

        失败/校验不通过的组直接缺席，调用方据此回退原裁剪链路；``timeout_seconds`` 是
        导出侧的总时长预算，超时未完成的组本轮跳过（后台仍会跑完并写缓存，下次直接复用）。
        """
        groups = self.plan(links, budget_key=budget_key)
        if not groups:
            return {}
        if self._media_provider is None or (publish and self._publisher is None):
            return {}
        # 同一批次最多 N 组，逐组串行发布、并行生成：生成由 media 的全局信号量封顶，
        # 这里并发 3 组足够把链接级等待摊平，又不会把中转打爆。
        pool = ThreadPoolExecutor(
            max_workers=min(self._max_workers, len(groups)),
            thread_name_prefix="pp-sku-redraw",
        )
        results: dict[tuple[int, str], str] = {}
        try:
            from contextvars import copy_context  # noqa: PLC0415

            futures = {
                pool.submit(
                    copy_context().run,
                    self._ensure_group,
                    group,
                    workspace_id=workspace_id,
                    budget_key=budget_key,
                ): group
                for group in groups
            }
            if timeout_seconds is not None:
                done, pending = wait(list(futures), timeout=max(1.0, float(timeout_seconds)))
                if pending:
                    logger.info(
                        "sku redraw deadline reached groups=%d pending=%d",
                        len(futures), len(pending),
                    )
            else:
                done, pending = set(futures), set()
            for future in futures:
                if future not in done:
                    continue
                group = futures[future]
                try:
                    outcome = future.result()
                except Exception:  # noqa: BLE001 - 单组失败不影响整批导出
                    logger.warning(
                        "sku redraw group failed sig=%s", group.signature[:12], exc_info=True,
                    )
                    continue
                if outcome is None or not outcome.panels:
                    continue
                for key, panel in outcome.panels.items():
                    if publish:
                        url = self._publish(panel, workspace_id)
                        if not url:
                            continue
                        results[key] = url
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if results:
            logger.info(
                "sku redraw applied groups=%d variants=%d budget_key=%s",
                len(groups), len(results), budget_key,
            )
        return results

    def preview_panel(
        self,
        group: sku_redraw.RedrawGroup,
        variant_key: str,
        *,
        workspace_id: str,
        budget_key: str,
        image_url: str = "",
    ) -> bytes | None:
        """预检单图：命中缓存直接返回，否则现场生成一次（同组共享锁，不重复付费）。

        ``image_url`` 用于「同一张原图被多个变种共用」的情况：共用图的第 2、3 个变种不是
        槽位，但成品完全相同，按原图 URL 命中同一格即可，不必再生成。
        """
        # 先按变种键精确命中槽位；同组里其他格可能恰好与传入 image_url 相同，
        # 若把两个条件放在同一轮循环里会被排序靠前的格子劫持，返回错面板。
        target = None
        for cell in group.cells:
            if cell.slot is not None and str(cell.slot.variant_key) == str(variant_key):
                target = cell.slot
                break
        if target is None and image_url:
            for cell in group.cells:
                if cell.slot is not None and cell.image_url == image_url:
                    target = cell.slot
                    break
        if target is None:
            return None
        outcome = self._ensure_group(group, workspace_id=workspace_id, budget_key=budget_key)
        if outcome is None:
            return None
        return outcome.panels.get(_slot_key(target))

    def cached_panel(
        self,
        group: sku_redraw.RedrawGroup,
        variant_key: str,
    ) -> bytes | None:
        """只读缓存（不触发生图）：导出前快速判断是否已有重绘成品。"""
        for cell in group.cells:
            if cell.slot is not None and str(cell.slot.variant_key) == str(variant_key):
                panels = self._read_cache(group)
                if panels is None:
                    return None
                return panels.get(_slot_key(cell.slot))
        return None

    def cached_panels_for_draft(self, draft_id: int) -> dict[str, bytes]:
        """只读缓存：返回该链接所有已落盘的重绘成品（变种键 → 图片字节）。

        成品库/发布页展示与提交 SKU 图时用：只读缓存，不触发生图、不消耗积分，
        也不依赖本次进程内的分组/预算状态。
        """
        target = int(draft_id or 0)
        result: dict[str, bytes] = {}
        if target <= 0:
            return result
        try:
            meta_paths = self._meta_paths_by_draft().get(target, ())
        except OSError:
            return result
        for meta_path in meta_paths:
            try:
                meta = json.loads(meta_path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or str(meta.get("status") or "") != "ok":
                continue
            panels = meta.get("panels")
            if not isinstance(panels, list):
                continue
            directory = meta_path.parent
            for item in panels:
                if not isinstance(item, dict):
                    continue
                slot = item.get("slot") or []
                if not isinstance(slot, list) or len(slot) != 2:
                    continue
                try:
                    slot_draft = int(slot[0])
                except (TypeError, ValueError):
                    continue
                if slot_draft != target:
                    continue
                variant_key = str(slot[1])
                file_name = str(item.get("file") or "")
                if not variant_key or not file_name or variant_key in result:
                    continue
                try:
                    content = (directory / file_name).read_bytes()
                except OSError:
                    continue
                if content:
                    result[variant_key] = content
        return result

    def _meta_paths_by_draft(self) -> dict[int, tuple[Path, ...]]:
        """草稿 → 该草稿落盘缓存 meta 文件的倒排索引（带目录 mtime 失效）。

        成品库一次聚合会为几十条 AI 成品逐条调用 :meth:`cached_panels_for_draft`，
        每次都 ``glob("*/*.json")`` 并解析全部 meta，等于 O(草稿数 × 缓存数)。
        这里缓存一份倒排索引：缓存目录集合/mtime 没变就直接复用，避免重复扫描。
        写入缓存后 ``_write_cache`` 会主动丢弃索引，保证新成品立即可见。
        """
        signature_parts: list[tuple[str, int]] = []
        try:
            shard_dirs = [entry for entry in self._cache_root.iterdir() if entry.is_dir()]
            for shard in shard_dirs:
                signature_parts.append((shard.name, int(shard.stat().st_mtime_ns)))
        except OSError:
            return {}
        # 同一缓存根目录可能被多个实例共享：子目录里任何 meta 增删（含其它进程）
        # 都要让倒排索引失效，因此把子目录自身的 mtime 也纳入签名；
        # 每个 shard 目录只列一次，不随调用次数放大开销。
        root_mtime = tuple(sorted(signature_parts))
        with self._cache_index_lock:
            cached = self._cache_index
            if cached is not None and cached[0] == root_mtime:
                return cached[1]
        index: dict[int, list[Path]] = {}
        try:
            meta_paths = sorted(self._cache_root.glob("*/*.json"))
        except OSError:
            return {}
        for meta_path in meta_paths:
            try:
                meta = json.loads(meta_path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or str(meta.get("status") or "") != "ok":
                continue
            slotted_drafts: set[int] = set()
            for item in meta.get("panels") or []:
                if not isinstance(item, dict):
                    continue
                slot = item.get("slot") or []
                if not isinstance(slot, list) or len(slot) != 2:
                    continue
                try:
                    slotted_drafts.add(int(slot[0]))
                except (TypeError, ValueError):
                    continue
            for draft_id in slotted_drafts:
                index.setdefault(draft_id, []).append(meta_path)
        frozen = {
            draft_id: tuple(paths) for draft_id, paths in index.items()
        }
        with self._cache_index_lock:
            self._cache_index = (root_mtime, frozen)
        return frozen

    # ------------------------------------------------------------------ 预算
    def _remaining_budget(self, budget_key: str) -> int:
        with self._budget_lock:
            used = self._budget.get(budget_key, 0)
        return max(0, self.max_groups_per_task - used)

    def _claim_budget(self, budget_key: str) -> bool:
        with self._budget_lock:
            used = self._budget.get(budget_key, 0)
            if used >= self.max_groups_per_task:
                return False
            self._budget[budget_key] = used + 1
            return True

    # ------------------------------------------------------------------ 生成
    def _group_lock(self, signature: str) -> threading.Lock:
        with self._lock_guard:
            lock = self._locks.get(signature)
            if lock is None:
                lock = threading.Lock()
                self._locks[signature] = lock
            return lock

    def _ensure_group(
        self,
        group: sku_redraw.RedrawGroup,
        *,
        workspace_id: str,
        budget_key: str,
    ) -> RedrawOutcome | None:
        cached = self._read_cache(group)
        if cached is not None:
            return RedrawOutcome(panels=cached, from_cache=True)
        failure = self._read_failure(group)
        if failure:
            return None
        with self._group_lock(group.signature):
            cached = self._read_cache(group)
            if cached is not None:
                return RedrawOutcome(panels=cached, from_cache=True)
            failure = self._read_failure(group)
            if failure:
                return None
            if not self._claim_budget(budget_key):
                return None
            try:
                panels = self._generate(group)
            except Exception as exc:  # noqa: BLE001 - 单组生图失败只影响该组
                reason = str(exc)[:200] or exc.__class__.__name__
                logger.warning(
                    "sku redraw generate failed sig=%s reason=%s",
                    group.signature[:12], reason,
                )
                self._write_failure(group, reason)
                return None
            self._write_cache(group, panels)
            return RedrawOutcome(panels=panels)

    def _generate(
        self, group: sku_redraw.RedrawGroup
    ) -> dict[tuple[int, str], bytes]:
        if Image is None:
            raise RuntimeError("Pillow is required for sku redraw")
        media = self._media_provider() if self._media_provider is not None else None
        if media is None:
            raise RuntimeError("image provider is not configured")
        # 只把有商品的格子当参考图送入生图；留白格靠提示词要求纯白，不占参考位。
        filled = group.filled_cells
        # 采集保存的 SKU 图常带 CDN 缩略参数（如 imageMogr2 thumbnail/50x9999，实测 50x50），
        # 直接当参考图会让重绘成品发糊；先提升为原图规格再送生图。
        from .infrastructure.media import _normalize_reference_url  # noqa: PLC0415

        generated = media.generate(
            stage="sku_grid",
            prompt=sku_redraw.build_grid_prompt(len(filled)),
            reference_values=[
                _normalize_reference_url(cell.image_url) or cell.image_url for cell in filled
            ],
            image_size=REDRAW_IMAGE_SIZE,
        )
        panels = self._split_grid(generated)
        if len(panels) != sku_redraw.GRID_CELL_COUNT:
            raise RuntimeError("generated grid cannot be split into four panels")
        # 只校验有商品的格子：留白格天然相似，按整组比会把正常留白图误判成重复。
        filled_panels = [panel for cell, panel in zip(group.cells, panels) if not cell.blank]
        fingerprints = [self._fingerprint(panel) for panel in filled_panels]
        if len(set(fingerprints)) != len(fingerprints):
            raise RuntimeError("redraw contains repeated panels")
        if self._panels_too_similar(filled_panels):
            raise RuntimeError("redraw panels are nearly identical")
        for index, panel in enumerate(filled_panels):
            problem = self._panel_problem(panel)
            if problem:
                raise RuntimeError(f"redraw panel {index + 1} rejected: {problem}")
        result: dict[tuple[int, str], bytes] = {}
        for cell, panel in zip(group.filled_cells, filled_panels):
            if cell.slot is None:
                continue
            result[_slot_key(cell.slot)] = panel
        return result

    def _split_grid(self, generated: Any) -> list[bytes]:
        """按整数 50/50 四象限裁切四宫格。

        不能用带「重复格校验」的 premium 拆格器：留白格本来就是同样的纯白，会被判成
        「四格重复」而整组失败。这里只做几何裁切，重复/近似校验在 ``_generate`` 里只对
        有商品的格子做。
        """
        with Image.open(BytesIO(generated.content)) as opened:  # type: ignore[union-attr]
            opened.load()
            image = opened.convert("RGB")
        width, height = image.size
        if width < sku_redraw.GRID_CELL_COUNT or height < sku_redraw.GRID_CELL_COUNT:
            raise RuntimeError("generated grid is too small")
        half_x, half_y = width // 2, height // 2
        boxes = (
            (0, 0, half_x, half_y),
            (half_x, 0, width, half_y),
            (0, half_y, half_x, height),
            (half_x, half_y, width, height),
        )
        panels: list[bytes] = []
        for box in boxes:
            buffer = BytesIO()
            image.crop(box).save(buffer, format="PNG")
            panels.append(self._square_800(buffer.getvalue()))
        return panels

    @staticmethod
    def _square_800(content: bytes) -> bytes:
        """居中裁方 + LANCZOS 缩放到 800×800 JPEG（店小秘硬性要求）。"""
        with Image.open(BytesIO(content)) as opened:  # type: ignore[union-attr]
            opened.load()
            image = opened.convert("RGB")
        width, height = image.size
        side = min(width, height)
        left = (width - side) // 2
        top = (height - side) // 2
        image = image.crop((left, top, left + side, top + side))
        target = MIN_SKU_IMAGE_SIZE
        if side != target:
            image = image.resize((target, target), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=REDRAW_JPEG_QUALITY)
        return buffer.getvalue()

    @staticmethod
    def _fingerprint(content: bytes) -> str:
        with Image.open(BytesIO(content)) as opened:  # type: ignore[union-attr]
            image = opened.convert("RGB").resize((32, 32))
        return hashlib.sha256(image.tobytes()).hexdigest()

    @staticmethod
    def _panels_too_similar(panels: Sequence[bytes]) -> bool:
        """四格画面几乎一样：模型没按四宫格出图（或把一张图裁成四块）时判失败。

        指纹只能抓逐字节重复；JPEG 二次编码后「同一格复制」不会逐字节相同，这里再用
        32×32 平均差兜底。必须按 RGB 三通道比较：转灰度后纯红与纯绿的亮度几乎一样
        （76 / 75），会把「同款不同色」的正常四宫格误判成重复。阈值取得很低（0~255
        尺度上的 2），只拦「几乎一模一样」。
        """
        samples: list[bytes] = []
        for panel in panels:
            with Image.open(BytesIO(panel)) as opened:  # type: ignore[union-attr]
                samples.append(opened.convert("RGB").resize((32, 32)).tobytes())
        for left in range(len(samples)):
            for right in range(left + 1, len(samples)):
                first, second = samples[left], samples[right]
                mean_diff = sum(abs(a - b) for a, b in zip(first, second)) / len(first)
                if mean_diff < 2.0:
                    return True
        return False

    def _panel_problem(self, content: bytes) -> str:
        """单格质检：检出中文 / 显著排版文字即判不合格（OCR 不可用时不阻断）。"""
        if self._inspector is None:
            return ""
        try:
            inspection = self._inspector(content)
        except Exception:  # noqa: BLE001 - OCR 异常按「无法判定」放行，不影响主流程
            return ""
        if not isinstance(inspection, Mapping):
            return ""
        if inspection.get("has_chinese") or inspection.get("chinese"):
            return "chinese_text"
        if inspection.get("prominent"):
            return "prominent_text"
        return ""

    # ------------------------------------------------------------------ 发布
    def _publish(self, content: bytes, workspace_id: str) -> str:
        if self._publisher is None or not content:
            return ""
        try:
            url = str(self._publisher(content, "image/jpeg", workspace_id) or "").strip()
        except Exception:  # noqa: BLE001 - 发布失败按该变种未重绘处理
            logger.warning("sku redraw publish failed", exc_info=True)
            return ""
        return url if url.startswith("https://") else ""

    # ------------------------------------------------------------------ 缓存
    def _cache_paths(self, signature: str) -> tuple[Path, Path]:
        """返回 ``(缓存目录, 元数据文件)``；面板图片与元数据放在同一目录。"""
        directory = self._cache_root / signature[:2]
        directory.mkdir(parents=True, exist_ok=True)
        return directory, directory / f"{signature}.json"

    def _read_cache(
        self, group: sku_redraw.RedrawGroup
    ) -> dict[tuple[int, str], bytes] | None:
        _, meta_path = self._cache_paths(group.signature)
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or str(meta.get("status") or "") != "ok":
            return None
        panels = meta.get("panels")
        if not isinstance(panels, list):
            return None
        result: dict[tuple[int, str], bytes] = {}
        directory = meta_path.parent
        for item in panels:
            if not isinstance(item, dict) or item.get("slot") is None:
                continue
            slot = item.get("slot") or []
            if not isinstance(slot, list) or len(slot) != 2:
                continue
            file_name = str(item.get("file") or "")
            if not file_name:
                continue
            try:
                content = (directory / file_name).read_bytes()
            except OSError:
                return None
            result[(int(slot[0]), str(slot[1]))] = content
        return result or None

    def _read_failure(self, group: sku_redraw.RedrawGroup) -> str:
        _, meta_path = self._cache_paths(group.signature)
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except (OSError, ValueError):
            return ""
        if not isinstance(meta, dict) or str(meta.get("status") or "") != "failed":
            return ""
        created_at = float(meta.get("created_at") or 0.0)
        if created_at and time.time() - created_at > FAILED_CACHE_TTL_SECONDS:
            return ""
        return str(meta.get("reason") or "failed")

    def _write_cache(
        self,
        group: sku_redraw.RedrawGroup,
        panels: Mapping[tuple[int, str], bytes],
    ) -> None:
        directory, meta_path = self._cache_paths(group.signature)
        entries: list[dict[str, Any]] = []
        try:
            for index, (key, content) in enumerate(panels.items(), start=1):
                file_name = f"{group.signature}-{index}.jpg"
                (directory / file_name).write_bytes(content)
                entries.append({"slot": [int(key[0]), str(key[1])], "file": file_name})
            meta_path.write_text(
                json.dumps(
                    {
                        "status": "ok",
                        "signature": group.signature,
                        "created_at": time.time(),
                        "panels": entries,
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        except OSError:
            logger.warning("sku redraw cache write failed sig=%s", group.signature[:12])
        finally:
            with self._cache_index_lock:
                self._cache_index = None

    def _write_failure(self, group: sku_redraw.RedrawGroup, reason: str) -> None:
        _, meta_path = self._cache_paths(group.signature)
        try:
            meta_path.write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "signature": group.signature,
                        "created_at": time.time(),
                        "reason": reason,
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        except OSError:
            pass
        finally:
            with self._cache_index_lock:
                self._cache_index = None
