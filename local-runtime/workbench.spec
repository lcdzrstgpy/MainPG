# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：本地工作台桌面版（onedir）。

构建步骤（见 build_installer.ps1）：
    1. 先执行 web-frontend 的 `npm run build` 生成 dist；
    2. `python -m PyInstaller workbench.spec --noconfirm --clean`；
    3. 复制图标，但绝不复制 gitignored 的本地凭据、数据库或用户产物；
    4. 压缩 dist\\MainPG 得到安装包 zip。

关键打包点：
- 迁移 SQL：运行期按 `Path(__file__)` 相对位置读取，必须按原目录结构打进包；
- 前端 dist：打进 _internal\\web-frontend\\dist（_frontend_dist_dir 优先从 _MEIPASS 读取）；
- 第三方包：uvicorn / qcloud_cos / rapidocr_onnxruntime / onnxruntime / openpyxl 收集完整
  （含数据文件与 DLL，避免动态加载缺失）。
"""
import os
import re

from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH)  # local-runtime
REPO = ROOT.parent

datas: list = []
binaries: list = []
hiddenimports: list = []

# 第三方包完整收集（datas/binaries/hiddenimports）
# 说明：uvicorn 在运行期会惰性加载 websockets/wsproto，若不显式 collect 会导致
# 打包产物启动时出现 "Unsupported upgrade request" 警告，故补充进收集列表。
# 注意 onnxruntime：这里按「导入包名」收集，收的就是构建机上当前装的那个发行版。
# Windows 构建机在 build_installer.ps1 第 3 步装了 onnxruntime-directml（DirectML GPU
# 加速，N/A/I 通吃、免 CUDA），所以 Windows 包内置 GPU 版；mac 构建机仍是 CPU 版。
# 运行期选哪个后端见 wh_local/media_enhance.py 的 _select_providers()。
for _pkg in ("uvicorn", "qcloud_cos", "rapidocr_onnxruntime", "onnxruntime", "openpyxl", "PIL", "websockets", "wsproto", "playwright"):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h

# 运行期按 Path(__file__) 相对位置读取的迁移 SQL（必须按原目录结构打进包）。
# 自动扫描 wh_local 下所有 migrations 目录：以前是手写白名单，新增模块（如 order_profit）
# 忘记登记就会导致冻结版缺表、启动即崩，所以这里改成自动收集。
_migration_dirs = sorted(
    path for path in (ROOT / "wh_local").rglob("migrations") if path.is_dir()
)
for _src in _migration_dirs:
    datas.append((str(_src), _src.relative_to(ROOT).as_posix()))
print(f"[workbench.spec] bundled {len(_migration_dirs)} migration dirs")
if not any(path.parts[-2] == "order_profit" for path in _migration_dirs):
    print("[workbench.spec] WARNING: 未找到 order_profit/migrations，订单利润会缺表")

# 主题商店的可下载主题包（chinese / violet / dessert / diamond / quirky）。
# 2026-10-22：以前漏了这一项，安装版 /themes 恒返回空数组，用户在主题商店里
# 永远看不到这些主题（BUILTIN 只有 classic/sunset/peach/alpine）。
# 后端按 wh_local/data/themes 相对位置找目录，打包后落在 _internal 下，
# 正好命中 main.py 里 sys._MEIPASS 那个候选路径。
# 2026-10-29：整个 data 一起收。原来只收 data/themes，导致新增的
# data/temu_gateway.json（随包下发的服务商凭据）打不进包。
_data_dir = ROOT / "wh_local/data"
if _data_dir.is_dir():
    datas.append((str(_data_dir), "wh_local/data"))
else:
    print("[workbench.spec] WARNING: 缺失 wh_local/data")

# 妙手导入官方模板（妙手导出按 Path(__file__) 相对位置读取）。只打包官方模板本身，
# generated/ 下的精简缓存由运行期首次导出时自动生成，不随包分发。
_ms_templates = ROOT / "wh_local/modules/product_processing/templates"
if _ms_templates.is_dir():
    for _tpl in _ms_templates.glob("*.xlsx"):
        datas.append((str(_tpl), "wh_local/modules/product_processing/templates"))
else:
    print("[workbench.spec] WARNING: 妙手导入模板目录不存在")

# 模块目录里按 Path(__file__) 同目录读取的数据文件（product_processing/domain/
# scene_props.json、content_reference_sources.json 等）。以前只收 data/ 和 templates/，
# 这些 json 会被漏掉，冻结版一用到品类场景就 FileNotFoundError。
# *.local.json 是本地凭据，永远不进包。
_secret_json = re.compile(r"\.local\.json$")
_module_data_files = [
    path for path in (ROOT / "wh_local" / "modules").rglob("*")
    if path.is_file()
    and path.suffix.lower() in {".json", ".csv"}
    and not _secret_json.search(path.name)
]
for _f in _module_data_files:
    datas.append((str(_f), _f.relative_to(ROOT).as_posix().rsplit("/", 1)[0]))
print(f"[workbench.spec] bundled {len(_module_data_files)} module data files")

# 设计资源库（底图/组件 PNG）：DesignCompositor 拼图必需。以前只从开发者本机
# ~/PycharmProjects/pythonProject 读取，装包后找不到资源就退化成「白底+英文兜底
# 标题」。这里把 domain/assets/design 下的图片按原相对路径打进 _MEIPASS，运行期由
# design_assets.py::_bundled_asset_root() 定位。
_design_assets_dir = ROOT / "wh_local" / "modules" / "product_processing" / "domain" / "assets" / "design"
_design_image_files = [
    path for path in _design_assets_dir.rglob("*")
    if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
] if _design_assets_dir.is_dir() else []
for _f in _design_image_files:
    datas.append((str(_f), _f.relative_to(ROOT).as_posix().rsplit("/", 1)[0]))
print(f"[workbench.spec] bundled {len(_design_image_files)} design asset images")

# 麻将 3D 渲染依赖 tools/（render_tile.py 与 presets/ 素材），
# mahjong_render 按 parents[4]/tools 定位；不收就会静默退化成无牌面素材。
_tools_dir = ROOT / "tools"
if _tools_dir.is_dir():
    datas.append((str(_tools_dir), "tools"))
else:
    print("[workbench.spec] WARNING: 缺失 tools/（麻将渲染与牌面素材将不可用）")

# 浏览器插件源码目录：店铺账号 →「打开独立浏览器」会用 --load-extension 加载它，
# 实现多账号并行。以前只认仓库根目录的 W-H-browser-extension-v*，冻结版里根本没有
# 这个目录，用户点开浏览器就报「没有找到已解压的浏览器插件目录」。
_ext_dirs = [
    path for path in REPO.glob("W-H-browser-extension-v*")
    if path.is_dir() and (path / "manifest.json").is_file()
]
if _ext_dirs:
    def _ext_version(path: Path):
        found = re.search(r"v(\d+(?:\.\d+)*)", path.name)
        return tuple(int(part) for part in found.group(1).split(".")) if found else (0,)

    _latest_ext = max(_ext_dirs, key=_ext_version)
    datas.append((str(_latest_ext), "browser-extension"))
    print(f"[workbench.spec] bundled browser extension {_latest_ext.name}")
else:
    print("[workbench.spec] WARNING: 没有找到 W-H-browser-extension-v*，多账号浏览器将无法加载插件")

# 前端构建产物（web-frontend/dist → _internal/web-frontend/dist）
_frontend_dist = REPO / "web-frontend" / "dist"
if _frontend_dist.is_dir():
    datas.append((str(_frontend_dist), "web-frontend/dist"))
else:
    print("[workbench.spec] WARNING: web-frontend/dist 不存在，请先执行 npm run build")

# 启动卡片底图（launcher/splash_window.py 按 _MEIPASS 相对位置读取）。
# 只用一张静态图：卡片用 PIL 逐帧绘制并整体浮动，不需要视频解码（PIL 也解不了 mp4）。
_splash_assets = ROOT / "launcher" / "assets" / "splash"
if _splash_assets.is_dir():
    datas.append((str(_splash_assets), "launcher/assets/splash"))
else:
    print("[workbench.spec] WARNING: 启动卡片素材目录不存在（launcher/assets/splash）")

# 启动卡片依赖 PySide6（launcher/splash_qt.py）。缺了不会让打包失败 ——
# 运行时会静默回落成「等 2.5 秒开浏览器」，但用户看到的是白屏空窗，等于这个
# 功能白做。PyInstaller 对缺失的 import 也不报错，所以这里必须自己把关。
import sys as _build_sys

try:
    import PySide6  # noqa: F401

    # 只 import PySide6 不够：1.5.8 就是这样过了检查、到用户机器上却不起卡片。
    # 真正用到的是 QtWidgets，它要连 Qt6*.dll 与 shiboken6 一起装载成功才算数。
    from PySide6 import QtWidgets  # noqa: F401

    print(f"[workbench.spec] PySide6 {PySide6.__version__} 可用"
          f"（python {_build_sys.version.split()[0]}，QtWidgets 装载成功），启动卡片随包分发")
except Exception as _exc:  # noqa: BLE001 - 打包机环境缺失要显式告警
    print("=" * 72)
    print("[workbench.spec] !! PySide6 不可用 —— 启动卡片将不会生效！")
    print(f"[workbench.spec] !! 失败原因: {type(_exc).__name__}: {_exc}")
    print(f"[workbench.spec] !! 构建用的 Python: {_build_sys.version.split()[0]}")
    print("[workbench.spec] !! 请在构建机、用同一个 Python 执行:  python -m pip install PySide6")
    print("[workbench.spec] !! 然后确认 `python -c \"from PySide6 import QtWidgets\"` 不报错")
    print("[workbench.spec] !! 否则打出的包双击后要白等 2.5 秒才开浏览器")
    print("=" * 72)

# 启动卡片模块是在 run_workbench._start_splash() 里延迟导入的，显式声明一次，
# 免得静态分析漏掉 → 打包后卡片永远起不来（静默回落成「等 2.5 秒开浏览器」）。
hiddenimports.append("launcher.splash_qt")

# Optional low-resource distractor detector (person/cat/dog). Missing model is
# safe at runtime, but official builds include it for reference-image cleanup.
_distractor_models = ROOT / "wh_local" / "price_verification" / "sourcing" / "models"
if _distractor_models.is_dir():
    datas.append((str(_distractor_models), "wh_local/price_verification/sourcing/models"))

# POD 交付图清晰化模型（Real-ESRGAN 4× 超分）。media_enhance._model_path 按 __file__/_MEIPASS
# 相对位置读取；缺失时只做 USM 锐化，不影响生图。
_enhance_models = ROOT / "wh_local" / "models"
if _enhance_models.is_dir():
    datas.append((str(_enhance_models), "wh_local/models"))
else:
    print("[workbench.spec] WARNING: wh_local/models 不存在，清晰化将只做 USM 锐化")

# 启动卡片是在 launcher/splash_qt.py 里用 PySide6 画的（无边框透明窗口）。
# 复用 launcher/MainPG-Launcher.spec 的裁剪思路，排除没用到的大模块，
# 否则 PySide6 全家桶会让安装包白白多出几十 MB。
_PYSIDE_EXCLUDES = [
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtNetwork",
    "PySide6.QtPdf", "PySide6.QtSvg", "PySide6.QtOpenGL",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
    "PySide6.QtMultimedia", "PySide6.QtCharts", "PySide6.QtDataVisualization",
]

a = Analysis(
    [str(ROOT / "run_workbench.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=_PYSIDE_EXCLUDES,
    noarchive=False,
)

# ---------------------------------------------------------------------------
# 剔除「毒」二进制：PyInstaller 会顺着 PATH / 第三方包把系统里的 ICU 与
# PostgreSQL 版 OpenSSL 一起拖进 _internal 根目录。它们和随包的 Qt6Core.dll
# 版本不匹配（Windows 报 ERROR_PROC_NOT_FOUND / 127），导致启动卡片加载
# QtWidgets 失败、静默降级——1.5.8/1.5.9 用户端没有卡片就是这个原因。
# 与 MainPG-Launcher.spec 保持同一套过滤规则，两边不能只修一个。
_ICU_RE = re.compile(r"^icu[a-z]+\d*\.dll$", re.IGNORECASE)


def _strip_poison_binaries(entry) -> bool:
    dest = entry[0] if isinstance(entry[0], str) else ""
    src = entry[1] if isinstance(entry[1], str) else ""
    base = os.path.basename(dest)
    if _ICU_RE.match(base):
        return True
    if "PostgreSQL" in src and base in ("libcrypto-3-x64.dll", "libssl-3-x64.dll"):
        return True
    return False


_removed = [entry for entry in a.binaries if _strip_poison_binaries(entry)]
a.binaries = [entry for entry in a.binaries if not _strip_poison_binaries(entry)]
if _removed:
    print("[workbench.spec] 已剔除不兼容的 ICU/OpenSSL（修复 Qt 卡片加载）：")
    for entry in _removed:
        print(f"[workbench.spec]   - {entry[0]}  <- {entry[1]}")

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MainPG",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    icon=str(ROOT / "app-icon.ico"),
    # 正式交付使用 windowed（无黑色控制台窗口），日志不影响功能
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="MainPG",
)
