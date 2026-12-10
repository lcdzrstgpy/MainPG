"""设计出图的字体解析（风格 → 字体族，带完整回退链）。

现状问题：``premium_composer._FONT_CANDIDATES_*`` 只硬编码 Arial / Segoe UI 两档，
所有品类、所有画风都是同一张脸，出图「不像设计」而不是「不像商品」。

这里改成「按画风选字族」，并保留仓储位：
    domain/assets/fonts/<family>/*.ttf|*.otf

字体族（先系统字体即可用，OFL 字体下载后放同名目录自动优先生效）：
    display     粗黑大字报       Impact / Bahnschrift / Arial Black
    geometric   几何无衬线       Montserrat / Segoe UI / Arial
    serif       优雅衬线         Playfair Display / Georgia / Constantia
    tech        科技窄体         Rajdhani / Bahnschrift / Tahoma
    rounded     圆润亲和         Nunito / Candara / Corbel
    humanist    人文无衬线       Lora / Palatino / Times

解析结果给出 4 个角色的具体字族文件：title / subtitle / price / cta。任一层都失败
时退到 Arial，最后退到 PIL 内置字体——出图不会因缺字体而抛异常。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

# 各字体族按「内置目录 → Windows → macOS → Linux」排回退链。
# 每项是 (文件名可选项, 权重)：先找 bold 版本，找不到再退 regular。
_FAMILY_STACKS: dict[str, tuple[tuple[str, ...], ...]] = {
    # 大字报：越粗越窄越好，Impact 是唯一自带窄粗造型的系统字体。
    "display": (
        ("Impact", "impact.ttf"),
        ("Bahnschrift", "bahnschrift.ttf"),
        ("Arial Black", "ariblk.ttf"),
        ("Arial Bold", "arialbd.ttf"),
        ("DejaVu Sans Bold", "DejaVuSans-Bold.ttf"),
    ),
    "geometric": (
        ("Montserrat", "Montserrat-Bold.ttf"),
        ("Montserrat", "Montserrat-SemiBold.ttf"),
        ("Segoe UI Semibold", "seguisb.ttf"),
        ("Segoe UI Bold", "segoeuib.ttf"),
        ("Arial Bold", "arialbd.ttf"),
        ("Helvetica", "Helvetica.ttc"),
        ("DejaVu Sans Bold", "DejaVuSans-Bold.ttf"),
    ),
    "serif": (
        ("Playfair Display", "PlayfairDisplay-Bold.ttf"),
        ("Georgia Bold", "georgiab.ttf"),
        ("Constantia Bold", "constanb.ttf"),
        ("Georgia", "georgia.ttf"),
        ("Palatino Linotype Bold", "palab.ttf"),
        ("Times New Roman Bold", "timesbd.ttf"),
        ("DejaVu Serif Bold", "DejaVuSerif-Bold.ttf"),
    ),
    "tech": (
        ("Rajdhani", "Rajdhani-Bold.ttf"),
        ("Bahnschrift", "bahnschrift.ttf"),
        ("Segoe UI Semibold", "seguisb.ttf"),
        ("Tahoma Bold", "tahomabd.ttf"),
        ("Arial Bold", "arialbd.ttf"),
        ("DejaVu Sans Condensed Bold", "DejaVuSansCondensed-Bold.ttf"),
    ),
    "rounded": (
        ("Nunito", "Nunito-Bold.ttf"),
        ("Candara Bold", "Candarab.ttf"),
        ("Corbel Bold", "corbelb.ttf"),
        ("Segoe UI Bold", "segoeuib.ttf"),
        ("Arial Bold", "arialbd.ttf"),
        ("DejaVu Sans Bold", "DejaVuSans-Bold.ttf"),
    ),
    "humanist": (
        ("Lora", "Lora-Bold.ttf"),
        ("Palatino Linotype", "pala.ttf"),
        ("Corbel", "corbel.ttf"),
        ("Candara", "Candara.ttf"),
        ("Arial", "arial.ttf"),
        ("DejaVu Serif", "DejaVuSerif.ttf"),
    ),
}

# 副文案 / 价格 / CTA 的「轻量同族」：优先用同族 regular，没有就退 Arial regular。
_REGULAR_BY_FAMILY: dict[str, tuple[tuple[str, ...], ...]] = {
    "display": (
        ("Bahnschrift", "bahnschrift.ttf"),
        ("Segoe UI Semibold", "seguisb.ttf"),
        ("Arial Bold", "arialbd.ttf"),
        ("DejaVu Sans Bold", "DejaVuSans-Bold.ttf"),
    ),
    "geometric": (
        ("Montserrat", "Montserrat-Medium.ttf"),
        ("Segoe UI", "segoeui.ttf"),
        ("Arial", "arial.ttf"),
        ("Helvetica", "Helvetica.ttc"),
        ("DejaVu Sans", "DejaVuSans.ttf"),
    ),
    "serif": (
        ("Playfair Display", "PlayfairDisplay-Regular.ttf"),
        ("Georgia", "georgia.ttf"),
        ("Constantia", "constan.ttf"),
        ("Palatino Linotype", "pala.ttf"),
        ("Times New Roman", "times.ttf"),
        ("DejaVu Serif", "DejaVuSerif.ttf"),
    ),
    "tech": (
        ("Rajdhani", "Rajdhani-SemiBold.ttf"),
        ("Bahnschrift", "bahnschrift.ttf"),
        ("Segoe UI", "segoeui.ttf"),
        ("Tahoma", "tahoma.ttf"),
        ("Arial", "arial.ttf"),
        ("DejaVu Sans Condensed", "DejaVuSansCondensed.ttf"),
    ),
    "rounded": (
        ("Nunito", "Nunito-Regular.ttf"),
        ("Candara", "Candara.ttf"),
        ("Corbel", "corbel.ttf"),
        ("Segoe UI", "segoeui.ttf"),
        ("Arial", "arial.ttf"),
        ("DejaVu Sans", "DejaVuSans.ttf"),
    ),
    "humanist": (
        ("Lora", "Lora-Regular.ttf"),
        ("Palatino Linotype", "pala.ttf"),
        ("Corbel", "corbel.ttf"),
        ("Arial", "arial.ttf"),
        ("DejaVu Serif", "DejaVuSerif.ttf"),
    ),
}

# 中文兜底链（英文标题为主，但类目/规格偶尔带汉字）：微软雅黑粗体最稳。
_CJK_STACK: tuple[tuple[str, ...], ...] = (
    ("Microsoft YaHei Bold", "msyhbd.ttc"),
    ("Microsoft YaHei", "msyh.ttc"),
    ("SimHei", "simhei.ttf"),
    ("PingFang SC", "PingFang.ttc"),
    ("Noto Sans CJK SC", "NotoSansCJK-Bold.ttc"),
    ("WenQuanYi Zen Hei", "wqy-zenhei.ttc"),
)

_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"

_WINDOWS_DIRS = (Path(r"C:\Windows\Fonts"),)
_POSIX_DIRS = (
    Path("/System/Library/Fonts"),
    Path("/Library/Fonts"),
    Path("/usr/share/fonts/truetype"),
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts"),
)


@lru_cache(maxsize=256)
def _locate(file_name: str) -> str:
    """按 内置目录 → 系统字体目录 找文件；找不到返回空串。"""
    if _FONTS_DIR.is_dir():
        # 允许 assets/fonts/<family>/<file> 两级或直接平铺
        direct = _FONTS_DIR / file_name
        if direct.is_file():
            return str(direct)
        for candidate in _FONTS_DIR.glob(f"*/{file_name}"):
            if candidate.is_file():
                return str(candidate)
    stem = Path(file_name).stem.lower()
    for directory in (*_WINDOWS_DIRS, *_POSIX_DIRS):
        if not directory.is_dir():
            continue
        direct = directory / file_name
        if direct.is_file():
            return str(direct)
        try:
            for candidate in directory.iterdir():
                if candidate.name.lower() == file_name.lower() or (
                    candidate.stem.lower() == stem and candidate.suffix.lower() in (".ttf", ".ttc", ".otf")
                ):
                    return str(candidate)
        except OSError:
            continue
    return ""


def _first_available(stack: tuple[tuple[str, ...], ...]) -> str:
    for family in stack:
        for file_name in family[1:]:
            found = _locate(file_name)
            if found:
                return found
    return ""


@lru_cache(maxsize=32)
def resolve_family(style: str) -> tuple[str, str]:
    """返回 (标题字体路径, 副文案字体路径)；两者都可能为空（调用方用 PIL 默认）。"""
    key = (style or "geometric").strip().lower()
    stack = _FAMILY_STACKS.get(key) or _FAMILY_STACKS["geometric"]
    regular = _REGULAR_BY_FAMILY.get(key) or _REGULAR_BY_FAMILY["geometric"]
    return _first_available(stack), _first_available(regular)


def resolve_fonts(category: str = "", style: str = "") -> dict[str, str]:
    """设计层要的 4 个角色 → 字体文件路径（缺项为空串）。

    category 目前只影响中文兜底是否启用；style 决定字族。返回结构固定，
    渲染层可以无脑取 ``fonts["title"]``。
    """
    family_key = style or "geometric"
    title, subtitle = resolve_family(family_key)
    cjk = _first_available(_CJK_STACK)
    return {
        "title": title or cjk or "",
        "subtitle": subtitle or title or cjk or "",
        "price": subtitle or title or "",
        "cta": title or subtitle or "",
        "cjk": cjk or "",
        "family": family_key,
        "category": category or "",
    }


# 品类 → 推荐字族（DesignDirector 的规则表，独立出来便于以后接模型覆盖）。
STYLE_FONT_HINTS: dict[str, str] = {
    "display": "促销/高张力/工具/运动",
    "geometric": "现代/家居/电子/通用",
    "serif": "收藏/艺术/服饰/美容",
    "tech": "电子/手机/视频游戏/工业",
    "rounded": "宠物/玩具/母婴/健康",
    "humanist": "图书/工艺品/庭院",
}


def fonts_dir() -> Path:
    """字体仓储目录（OFL 字体放这里，同名文件会优先生效）。"""
    return _FONTS_DIR