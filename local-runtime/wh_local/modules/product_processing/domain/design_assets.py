"""设计资源库的内存索引（背景底图 + 组件叠加层）。

数据源是两套离线生成的素材目录（各 19 个类目）：
    backgrounds/  ── 19 类 × 9~11 张 960² 不透明底图 + ``background_tags.json`` + ``index.csv``
    components/   ── 19 类 × 4 张 960² 透明 PNG（由 2×2 拼版拆出）
                     + ``component_tags_all.json`` + ``component_index_all.csv``

CSV/JSON 里是「语义行」（同类目同一张 PNG 会被复用成多种角色），真正的文件只有
每类 4 张组件；本模块负责把「类目 + 角色 + 标签」翻成**可直接打开的绝对路径**，
上层 DesignDirector 只按语义挑资源，不关心文件布局。

根目录解析顺序（第一条命中即用）：
    1. 环境变量 ``WH_DESIGN_ASSETS_ROOT``（其下需有 ``backgrounds/``、``components/``；
       或直接指向同时含两个资源目录的父目录，按存在的目录名自动识别）；
    2. 打包内置目录（PyInstaller frozen 时 ``_MEIPASS/wh_local/.../domain/assets/design``）；
    3. 本机开发默认两路径（``~/PycharmProjects/pythonProject/...``）；
    4. 仓库内 ``domain/assets/design/``（源码运行时用；构建时把两份资源拷到这里随包发布）。

索引惰性构建并缓存；文件缺失/0 字节（如 ``家居、厨房用品\\BKG-01.png`` 是坏文件）
在加载阶段就剔除，避免下游打开时炸。
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

# 资源库里固定用到的 7 个组件角色（CSV ``role`` 列取值）。
ROLE_ATMOS = "氛围装饰"
ROLE_TAG = "卖点标签"
ROLE_PROP = "场景道具"
ROLE_TITLE = "标题框"
ROLE_CORNER = "角标"
ROLE_PRICE = "价格框"
ROLE_CTA = "CTA按钮"
COMPONENT_ROLES = (ROLE_ATMOS, ROLE_TAG, ROLE_PROP, ROLE_TITLE, ROLE_CORNER, ROLE_PRICE, ROLE_CTA)

# 背景标签（``background_tags.json`` 的 tag 取值）→ 张力档位，供打分用。
TENSION_TAGS: dict[str, str] = {
    "低张力": "low",
    "中张力": "mid",
    "高张力": "high",
}

_ENV_ROOT = "WH_DESIGN_ASSETS_ROOT"
_REPO_ROOT = Path(__file__).resolve().parent / "assets" / "design"
_LOCAL_ROOT = Path.home() / "PycharmProjects" / "pythonProject"


def _bundled_asset_root() -> Path | None:
    """打包版（PyInstaller frozen）内置资源目录。

    冻结后 ``__file__`` 指向 PYZ 内的虚拟路径，``Path(__file__).parent`` 在磁盘上
    并不存在，故 ``_REPO_ROOT`` 一定落空。``workbench.spec`` 把
    ``wh_local/modules/product_processing/domain/assets/design`` 按原相对路径收进
    ``_MEIPASS``（onedir 下即 ``_internal``），这里据此定位。
    """
    if not getattr(sys, "frozen", False):
        return None
    candidate = (
        Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        / "wh_local"
        / "modules"
        / "product_processing"
        / "domain"
        / "assets"
        / "design"
    )
    return candidate if candidate.is_dir() else None


def _candidate_roots() -> list[Path]:
    candidates: list[Path] = []
    env = os.environ.get(_ENV_ROOT, "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    bundled = _bundled_asset_root()
    if bundled is not None:
        candidates.append(bundled)
    candidates.extend((_LOCAL_ROOT, _REPO_ROOT))
    return candidates


@dataclass(frozen=True)
class BackgroundAsset:
    category: str
    bkg_id: str
    path: Path
    tags: tuple[str, ...] = ()
    prompt: str = ""

    @property
    def tension(self) -> str:
        for tag in self.tags:
            if tag in TENSION_TAGS:
                return TENSION_TAGS[tag]
        return "mid"


@dataclass(frozen=True)
class ComponentAsset:
    category: str
    role: str
    comp_id: str
    path: Path
    suggest_alpha: float = 1.0
    prompt: str = ""


@dataclass
class CategoryAssets:
    """一个类目的全部素材。"""

    category: str
    style_brief: str = ""
    style: str = ""
    light: str = ""
    temp: int = 0
    tone: str = ""
    backgrounds: list[BackgroundAsset] = field(default_factory=list)
    components: list[ComponentAsset] = field(default_factory=list)

    def by_role(self, role: str) -> list[ComponentAsset]:
        return [item for item in self.components if item.role == role]


@dataclass
class AssetLibrary:
    root: Path
    categories: dict[str, CategoryAssets]

    @property
    def category_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.categories))

    def get(self, category: str) -> CategoryAssets | None:
        return self.categories.get(category)


# ─────────────────────────────────────────────────────────────────────────────
# 根目录解析
# ─────────────────────────────────────────────────────────────────────────────
def _looks_like_library(path: Path) -> bool:
    """目录下能同时找到背景与组件（文件名兼容两种布局）。"""
    names = {child.name for child in path.iterdir()} if path.is_dir() else set()
    has_bg = {"backgrounds", "background_resources"} & names
    has_comp = {"components", "component_resources_all"} & names
    return bool(has_bg and has_comp)


def _split_roots(root: Path) -> tuple[Path, Path] | None:
    """返回 (背景目录, 组件目录)；布局对不上返回 None。"""
    canonical = root / "backgrounds", root / "components"
    if all(item.is_dir() for item in canonical):
        return canonical
    alternate = root / "background_resources", root / "component_resources_all"
    if all(item.is_dir() for item in alternate):
        return alternate
    return None


def resolve_asset_roots() -> tuple[Path, Path] | None:
    """按环境变量 → 打包内置目录 → 本机开发路径 → 仓库内置目录的顺序找资源。"""
    for candidate in _candidate_roots():
        if candidate.is_dir():
            split = _split_roots(candidate)
            if split:
                return split
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 加载
# ─────────────────────────────────────────────────────────────────────────────
def _read_json(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_rows(path: Path) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def _usable(path: Path) -> bool:
    """存在且非空（0 字节图就是坏文件，打开时报 OutOfMemory）。"""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


_BKG_FILE_RE = re.compile(r"_?(BKG-\d+)_")


def _background_file_id(file_name: str) -> str:
    """从文件名里取 BKG 编号（兼容 ``类目_BKG-01_0001.png`` 与 ``BKG-01.png``）。"""
    match = _BKG_FILE_RE.search(file_name)
    return match.group(1) if match else ""


def _add_background(
    bucket: CategoryAssets,
    *,
    bkg_id: str,
    path: Path,
    tag_map: dict,
    prompt: str = "",
) -> None:
    if any(item.bkg_id == bkg_id for item in bucket.backgrounds):
        return
    tag_list = tag_map.get(bkg_id, []) if isinstance(tag_map, dict) else []
    bucket.backgrounds.append(
        BackgroundAsset(
            category=bucket.category,
            bkg_id=bkg_id,
            path=path,
            tags=tuple(str(tag) for tag in tag_list if tag),
            prompt=prompt,
        )
    )


def _load_backgrounds(
    root: Path, library: dict[str, CategoryAssets]
) -> None:
    tags = _read_json(root / "background_tags.json")
    rows = _read_rows(root / "index.csv")
    for row in rows:
        category = str(row.get("category", "")).strip()
        bkg_id = str(row.get("bkg_id", "")).strip()
        file_name = str(row.get("file_name", "")).strip()
        if not (category and bkg_id and file_name):
            continue
        path = root / category / file_name
        if not _usable(path):
            continue
        bucket = library.setdefault(category, CategoryAssets(category=category))
        category_tags = tags.get(category, {}) if isinstance(tags, dict) else {}
        if not bucket.style_brief and isinstance(category_tags, dict):
            bucket.style_brief = str(category_tags.get("style_brief", ""))
        tag_map = category_tags.get("bkgs", {}) if isinstance(category_tags, dict) else {}
        _add_background(
            bucket, bkg_id=bkg_id, path=path, tag_map=tag_map, prompt=str(row.get("prompt", ""))
        )

    # CSV 只覆盖了 9 个类目（90 行），另外 10 个类目的底图只躺在磁盘上：
    # 扫目录按文件名补录，保证 19 类都可选。
    try:
        for directory in root.iterdir():
            if not directory.is_dir():
                continue
            category = directory.name
            bucket = library.setdefault(category, CategoryAssets(category=category))
            category_tags = tags.get(category, {}) if isinstance(tags, dict) else {}
            if not bucket.style_brief and isinstance(category_tags, dict):
                bucket.style_brief = str(category_tags.get("style_brief", ""))
            tag_map = category_tags.get("bkgs", {}) if isinstance(category_tags, dict) else {}
            for file in sorted(directory.iterdir()):
                if file.suffix.lower() != ".png" or not _usable(file):
                    continue
                bkg_id = _background_file_id(file.name)
                if not bkg_id:
                    continue
                _add_background(bucket, bkg_id=bkg_id, path=file, tag_map=tag_map)
    except OSError:
        pass
    # 只有组件、没有底图的类目不算可用（出图必须有底图）。
    for category in [name for name, item in library.items() if not item.backgrounds]:
        library.pop(category, None)
    for item in library.values():
        item.backgrounds.sort(key=lambda bkg: bkg.bkg_id)


def _load_components(
    root: Path, library: dict[str, CategoryAssets]
) -> None:
    tags = _read_json(root / "component_tags_all.json")
    rows = _read_rows(root / "component_index_all.csv")
    # 同一张透明 PNG 在 CSV 里被复用于多个语义行；以 comp_id 去重，同 id 只留一行。
    seen: set[tuple[str, str]] = set()
    for row in rows:
        category = str(row.get("category", "")).strip()
        comp_file = str(row.get("comp_file", "")).strip()
        comp_id = str(row.get("comp_id", "")).strip()
        role = str(row.get("role", "")).strip()
        if not (category and comp_file and comp_id and role):
            continue
        key = (category, comp_id)
        if key in seen:
            continue
        path = root / category / comp_file
        if not _usable(path):
            continue
        seen.add(key)
        bucket = library.setdefault(category, CategoryAssets(category=category))
        meta = tags.get(category, {}) if isinstance(tags, dict) else {}
        if isinstance(meta, dict):
            bucket.style = bucket.style or str(meta.get("style", ""))
            bucket.light = bucket.light or str(meta.get("light", ""))
            bucket.tone = bucket.tone or str(meta.get("tone", ""))
            if not bucket.temp:
                try:
                    bucket.temp = int(meta.get("temp", 0) or 0)
                except (TypeError, ValueError):
                    bucket.temp = 0
        try:
            alpha = float(row.get("suggest_alpha", "") or 1.0)
        except ValueError:
            alpha = 1.0
        bucket.components.append(
            ComponentAsset(
                category=category,
                role=role,
                comp_id=comp_id,
                path=path,
                suggest_alpha=max(0.0, min(1.0, alpha)),
                prompt=str(row.get("prompt", "")),
            )
        )


def _build(backgrounds_root: str, components_root: str) -> AssetLibrary:
    library: dict[str, CategoryAssets] = {}
    _load_backgrounds(Path(backgrounds_root), library)
    _load_components(Path(components_root), library)
    return AssetLibrary(root=Path(backgrounds_root).parent, categories=library)


@lru_cache(maxsize=1)
def _cached_library(backgrounds_root: str, components_root: str) -> AssetLibrary:
    return _build(backgrounds_root, components_root)


def load_library(*, refresh: bool = False) -> AssetLibrary | None:
    """返回资源索引；找不到资源目录返回 None（调用方降级到旧排版）。

    ``refresh=True`` 时清一次缓存（测试/热更新用）。
    """
    roots = resolve_asset_roots()
    if roots is None:
        return None
    if refresh:
        _cached_library.cache_clear()
    return _cached_library(str(roots[0]), str(roots[1]))