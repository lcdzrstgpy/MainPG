"""图片中文质检门（OCR 后置质量门）。

对齐原项目 native_product_engine 的图片质量门（交接文档 §11.4）：生成完成后用本地 OCR
库（RapidOCR）检测图片是否含中文，检出即触发定向重绘——把中文替换成对应英文或删除。
OCR 是后置验证器，不是第一变换器（§15 确定性验证 → AI 修复 → 确定性复验）。

开关与配置：
- ``WH_PRODUCT_OCR_GATE`` ：默认 **0（关闭）**，与 POD 生图管线一致——生成图不做 OCR
  质检/重绘，避免因检出中文或 AI 排版文字而失败整条链接。设为 ``1`` 可重新开启；
- ``WH_PRODUCT_OCR_MAX_REPAIRS`` 控制最大重绘轮数（默认 1：首轮失败后允许再重绘一次，
  覆盖「产品本体印刷中文/字符」等难以一次修净的场景）；
- ``WH_PRODUCT_OCR_WORKERS`` 控制 OCR 推理并发上限（默认 2，范围 1-8）。草稿池的
  「SKU 规格图可用性判断」是批量只读场景，靠该并发值并行提速；
- ``WH_PRODUCT_OCR_THREADS`` 控制单个 OCR 会话的 CPU 线程数（默认 2，范围 1-8）。
  RapidOCR 的三段 onnx（det/cls/rec）默认按逻辑核数开线程，多路并发会把 CPU 打满。

OCR 关闭或库未安装/推理失败时返回 ``None``，表示"无法判断"，调用方跳过质检、不阻断流水线。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

# CJK 统一表意文字 + 扩展A（覆盖简体/繁体/日韩汉字）
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")

# OCR 推理前的下采样上限：横幅级中文/排版文字在 512px 下几乎不降精度，
# 但 RapidOCR CPU 推理时间可降 5-20 倍（1024px 面板全分辨率单次约 50-60s）。
_OCR_MAX_EDGE = 512

_ENGINE: Any = None
_ENGINE_LOCK = threading.Lock()
_ENGINE_ERROR: str | None = None


def _ocr_worker_limit() -> int:
    try:
        value = int(os.environ.get("WH_PRODUCT_OCR_WORKERS", "2").strip())
    except (TypeError, ValueError):
        return 2
    return max(1, min(value, 8))


def ocr_worker_limit() -> int:
    """OCR 推理并发上限（供草稿池 SKU 可用性判断等批量只读场景复用）。"""
    return _ocr_worker_limit()


def _ocr_thread_limit() -> int:
    try:
        value = int(os.environ.get("WH_PRODUCT_OCR_THREADS", "2").strip())
    except (TypeError, ValueError):
        return 2
    return max(1, min(value, 8))


def engine_kwargs() -> dict[str, int]:
    """RapidOCR 三段会话的线程参数：单会话限制 CPU 线程，避免多路并发超额订阅。"""

    threads = _ocr_thread_limit()
    return {
        "det_intra_op_num_threads": threads,
        "det_inter_op_num_threads": 1,
        "cls_intra_op_num_threads": threads,
        "cls_inter_op_num_threads": 1,
        "rec_intra_op_num_threads": threads,
        "rec_inter_op_num_threads": 1,
    }


_OCR_INFERENCE_SEMAPHORE = threading.BoundedSemaphore(_ocr_worker_limit())


def ocr_gate_enabled() -> bool:
    # 已按业务要求彻底关闭：生成图不再做 OCR 文字质检/中文重绘，避免「图可用但因文字被卡」。
    # 忽略 WH_PRODUCT_OCR_GATE 环境变量；如需临时重新启用，请改回原判断逻辑。
    return False


def max_repair_rounds() -> int:
    try:
        value = int(os.environ.get("WH_PRODUCT_OCR_MAX_REPAIRS", "1").strip())
    except (TypeError, ValueError):
        return 1
    return max(0, min(value, 4))


def _get_engine() -> Any:
    """惰性加载 RapidOCR 引擎（进程内单例，线程安全）。"""
    global _ENGINE, _ENGINE_ERROR
    if _ENGINE is None and _ENGINE_ERROR is None:
        with _ENGINE_LOCK:
            if _ENGINE is None and _ENGINE_ERROR is None:
                try:
                    _ensure_onnx_dll_searchable()
                    try:
                        import cv2  # type: ignore

                        cv2.setNumThreads(1)
                    except Exception:
                        pass
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore

                    try:
                        _ENGINE = RapidOCR(**engine_kwargs())
                    except Exception:
                        # 旧版本 RapidOCR 不认这些参数：退回默认构造（行为与之前一致）。
                        _ENGINE = RapidOCR()
                except Exception as exc:  # 未安装/模型下载失败/依赖缺失
                    _ENGINE_ERROR = f"{exc.__class__.__name__}: {str(exc)[:160]}"
    return _ENGINE


def _ensure_onnx_dll_searchable() -> None:
    """PyInstaller 打包后 onnxruntime 的 DLL 在 _internal\\onnxruntime\\capi 子目录，
    Python 3.8+ 不再把任意目录加入 DLL 搜索路径，需显式 add_dll_directory，
    否则 import onnxruntime 报 'DLL load failed while importing onnxruntime_pybind11_state'。
    源码运行与已可加载场景无需处理（直接跳过）。
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        import importlib.util

        spec = importlib.util.find_spec("onnxruntime")
        if spec and spec.submodule_search_locations:
            capi = Path(next(iter(spec.submodule_search_locations))) / "capi"
            if capi.is_dir():
                os.add_dll_directory(str(capi))
    except Exception:  # 目录不存在或已加载过等，均不阻断
        pass


def inspect_visible_text(content: bytes) -> dict[str, list[str]] | None:
    """一次 OCR 同时返回中文和显著排版文字，避免四宫格重复推理。

    ``prominent`` 只命中足够大的字框，用来拦截模型生成的海报标题/卖点；
    商品本体上的细小型号、花纹或数字不会仅因被 OCR 识别就被删除。
    OCR 关闭或不可用时返回 ``None``，由调用方按自身质量合同决定是否阻断。
    """
    if not ocr_gate_enabled():
        # 默认关闭 OCR 质检（对齐 POD 生图管线）：生成图不做文字检测/重绘，
        # 避免因检出中文或 AI 排版文字而判失败整条链接。
        return None
    inspection = _inspect_content(content)
    if inspection is None:
        return None
    chinese, prominent = inspection
    return {"chinese": chinese, "prominent": prominent}


def inspect_sku_text(content: bytes) -> dict[str, Any] | None:
    """只读中文检测入口，供「SKU 原图中文复核」与导出侧「避让中文裁剪」使用。

    与 ``inspect_visible_text`` 的唯一差异是不受 ``ocr_gate_enabled()`` 总开关约束：
    该开关只用于关闭生成链路的文字质检/重绘，SKU 原图复核是纯只读判定，必须照常执行。
    OCR 不可用或推理失败返回 ``None``，调用方据此标记 ``text_check_failed``。

    结论里带 ``chinese_boxes``（原图像素框 ``(x0, y0, x1, y1)``）：导出时要在不含中文的
    区域里裁出最大正方形，只给布尔值做不到；坐标随结论一起进内容哈希缓存，不额外推理。

    结果按图片内容哈希做进程内 LRU 缓存：同一张规格图被多个变种共用、或用户点
    「重新检测」时不会重复跑推理——OCR 是这条链路唯一的重活，缓存直接决定耗时。
    """
    digest = hashlib.sha256(content).hexdigest()
    cached = _sku_text_cache_get(digest)
    if cached is not None:
        return dict(cached)
    inspection = _inspect_content(content)
    if inspection is None:
        return None
    chinese, prominent = inspection
    result = {
        "chinese": chinese,
        "has_chinese": bool(chinese),
        # 显著排版文字（大号英文字母/数字/卖点标题）：SKU 重绘成品的质检依据——
        # 重绘要求「全图无任何文字」，只查中文会漏掉尺寸标注和英文卖点。
        "prominent": prominent,
        # 复用同一份 inspection 里的坐标，避免为了裁剪再跑一次 OCR。
        "chinese_boxes": _chinese_boxes(content) if chinese else [],
    }
    _sku_text_cache_put(digest, result)
    return dict(result)


# SKU 规格图中文检测的内容哈希缓存。上限按「一次批量 50 条链接 × 常见 5-10 张规格图」
# 估算，2048 条足够覆盖单次检测且不会长期吃内存；LRU 淘汰。
_SKU_TEXT_CACHE_LIMIT = 2048
_SKU_TEXT_CACHE: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_SKU_TEXT_CACHE_LOCK = threading.Lock()


def _sku_text_cache_get(digest: str) -> dict[str, Any] | None:
    with _SKU_TEXT_CACHE_LOCK:
        cached = _SKU_TEXT_CACHE.get(digest)
        if cached is None:
            return None
        _SKU_TEXT_CACHE.move_to_end(digest)
        return cached


def _sku_text_cache_put(digest: str, result: dict[str, Any]) -> None:
    with _SKU_TEXT_CACHE_LOCK:
        _SKU_TEXT_CACHE[digest] = result
        _SKU_TEXT_CACHE.move_to_end(digest)
        while len(_SKU_TEXT_CACHE) > _SKU_TEXT_CACHE_LIMIT:
            _SKU_TEXT_CACHE.popitem(last=False)


def _chinese_boxes(content: bytes) -> list[tuple[int, int, int, int]]:
    """中文框的容错包装：坐标提取失败不影响「检出中文」这个主结论。"""
    try:
        return list(detect_chinese_boxes(content) or [])
    except Exception:  # noqa: BLE001 - 坐标只是裁剪的增益，失败按「无坐标」处理
        return []


def _inspect_content(content: bytes) -> tuple[list[str], list[str]] | None:
    """OCR 推理主体：返回 (中文文本, 显著排版文本)；OCR 不可用/失败返回 ``None``。"""
    engine = _get_engine()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        with _OCR_INFERENCE_SEMAPHORE:
            opened = Image.open(io.BytesIO(content))
            # JPEG 先用 draft 让 libjpeg 按 1/2~1/8 抽样解码到接近 512：4096² 详情图
            # 全尺寸解码约 50MB，批量 OCR 时几路同时解码会把内存顶到高位。
            try:
                opened.draft("RGB", (_OCR_MAX_EDGE, _OCR_MAX_EDGE))
            except Exception:
                pass
            opened = opened.convert("RGB")
            width, height = opened.size
            edge = max(width, height)
            if edge > _OCR_MAX_EDGE:
                scale = _OCR_MAX_EDGE / edge
                opened = opened.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS,
                )
            # 比例类阈值（显著文字≥8%高/≥30%宽）与分辨率无关，用下采样后的尺寸计算即可。
            width, height = opened.size
            array = np.array(opened)
            result, _elapse = engine(array)
    except Exception:
        return None
    chinese: list[str] = []
    prominent: list[str] = []
    if not result:
        return chinese, prominent
    for line in result:
        if not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        text = str(line[1] or "").strip()
        if not text:
            continue
        score = float(line[2]) if len(line) > 2 and isinstance(line[2], (int, float)) else 1.0
        if score < 0.45:
            continue
        if _CJK_RE.search(text):
            chinese.append(text)
        box = line[0] if line else None
        try:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            box_width = max(xs) - min(xs)
            box_height = max(ys) - min(ys)
        except (TypeError, ValueError, IndexError):
            continue
        searchable = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "", text)
        width_ratio = box_width / max(width, 1)
        height_ratio = box_height / max(height, 1)
        # 显著文字只拦「跨面板海报横幅级」超大排版（高度≥10% 且宽度≥35%，或高度≥16%）。
        # 单面板内的产品印刷标记（牌面数字/字母、型号、花纹）、品牌标与常规包装文字
        # 通常不满足该比例，即使字大也不会命中，避免把商品本体设计/正常文字误判为
        # AI 横幅导致重绘死循环或整单失败；中文仍由 chinese 硬拦截，不在此处放宽。
        if (
            len(searchable) >= 6 and height_ratio >= 0.10 and width_ratio >= 0.35
        ) or (
            len(searchable) >= 6 and height_ratio >= 0.16
        ):
            prominent.append(text)
    return chinese, prominent


def recognize_text(content: bytes) -> list[str] | None:
    """返回 OCR 识别到的全部文本行（只读，不受 OCR 总开关约束）。

    供「原链接尺寸图复用」判断候选图是否真的带尺寸标注；引擎不可用/推理失败返回 None。
    """

    engine = _get_engine()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        with _OCR_INFERENCE_SEMAPHORE:
            opened = Image.open(io.BytesIO(content))
            # JPEG 先用 draft 让 libjpeg 按 1/2~1/8 抽样解码到接近 512：4096² 详情图
            # 全尺寸解码约 50MB，批量 OCR 时几路同时解码会把内存顶到高位。
            try:
                opened.draft("RGB", (_OCR_MAX_EDGE, _OCR_MAX_EDGE))
            except Exception:
                pass
            opened = opened.convert("RGB")
            width, height = opened.size
            edge = max(width, height)
            if edge > _OCR_MAX_EDGE:
                scale = _OCR_MAX_EDGE / edge
                opened = opened.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS,
                )
            result, _elapse = engine(np.array(opened))
    except Exception:
        return None
    lines: list[str] = []
    if not result:
        return lines
    for line in result:
        if not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        text = str(line[1] or "").strip()
        if not text:
            continue
        score = float(line[2]) if len(line) > 2 and isinstance(line[2], (int, float)) else 1.0
        if score >= 0.45:
            lines.append(text)
    return lines


def detect_chinese_text(content: bytes) -> list[str] | None:
    """返回图片中识别出的中文文本列表；无中文返回空列表；OCR 不可用返回 None。"""
    inspection = inspect_visible_text(content)
    return None if inspection is None else inspection["chinese"]


def detect_chinese_boxes(content: bytes) -> list[tuple[int, int, int, int]] | None:
    """返回中文文字的像素框 ``(x0, y0, x1, y1)``；无中文返回空列表，OCR 不可用返回 None。

    与 ``inspect_visible_text`` 的区别：不受 ``ocr_gate_enabled`` 总开关影响（营销图
    中文清理必须始终可用），并保留坐标供本地擦除使用。坐标相对传入图片的原始像素。
    """
    engine = _get_engine()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        with _OCR_INFERENCE_SEMAPHORE:
            opened = Image.open(io.BytesIO(content)).convert("RGB")
            full_width, full_height = opened.size
            scale = 1.0
            if max(full_width, full_height) > _OCR_MAX_EDGE:
                scale = _OCR_MAX_EDGE / float(max(full_width, full_height))
                opened = opened.resize(
                    (
                        max(1, int(full_width * scale)),
                        max(1, int(full_height * scale)),
                    ),
                    Image.LANCZOS,
                )
            result, _elapse = engine(np.array(opened))
    except Exception:
        return None
    boxes: list[tuple[int, int, int, int]] = []
    if not result:
        return boxes
    inverse = 1.0 / scale if scale else 1.0
    for line in result:
        if not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        text = str(line[1] or "").strip()
        if not text or not _CJK_RE.search(text):
            continue
        score = float(line[2]) if len(line) > 2 and isinstance(line[2], (int, float)) else 1.0
        if score < 0.45:
            continue
        points = line[0]
        if not isinstance(points, (list, tuple)) or len(points) < 2:
            continue
        try:
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
        except (TypeError, ValueError, IndexError):
            continue
        boxes.append(
            (
                max(0, int(min(xs) * inverse)),
                max(0, int(min(ys) * inverse)),
                max(1, int(max(xs) * inverse)),
                max(1, int(max(ys) * inverse)),
            )
        )
    return boxes


def recognize_text_boxes(
    content: bytes, *, max_edge: int = 1536
) -> list[tuple[str, tuple[int, int, int, int], float]] | None:
    """返回全量文字及其原图像素框 ``[(text, (x0, y0, x1, y1), score)]``。

    与 ``detect_chinese_boxes`` 的唯一差异是不过滤语种：尺寸图改版要同时拿到中文
    标签与「数字+单位」框，才能原位擦除并按同一坐标重绘。引擎不可用/失败返回 None。
    """
    engine = _get_engine()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        with _OCR_INFERENCE_SEMAPHORE:
            opened = Image.open(io.BytesIO(content)).convert("RGB")
            full_width, full_height = opened.size
            scale = 1.0
            if max(full_width, full_height) > max_edge:
                scale = max_edge / float(max(full_width, full_height))
                opened = opened.resize(
                    (
                        max(1, int(full_width * scale)),
                        max(1, int(full_height * scale)),
                    ),
                    Image.LANCZOS,
                )
            result, _elapse = engine(np.array(opened))
    except Exception:
        return None
    boxes: list[tuple[str, tuple[int, int, int, int], float]] = []
    inverse = 1.0 / scale if scale else 1.0
    for line in result or []:
        if not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        text = str(line[1] or "").strip()
        if not text:
            continue
        score = float(line[2]) if len(line) > 2 and isinstance(line[2], (int, float)) else 1.0
        points = line[0]
        if not isinstance(points, (list, tuple)) or len(points) < 2:
            continue
        try:
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
        except (TypeError, ValueError, IndexError):
            continue
        boxes.append(
            (
                text,
                (
                    max(0, int(min(xs) * inverse)),
                    max(0, int(min(ys) * inverse)),
                    max(1, int(max(xs) * inverse)),
                    max(1, int(max(ys) * inverse)),
                ),
                score,
            )
        )
    return boxes


def erase_chinese_text(
    content: bytes, *, pad_ratio: float = 0.18
) -> tuple[bytes, int]:
    """用本地 inpaint 擦掉图片里的中文文字，返回 ``(处理后图片, 擦除文字块数)``。

    营销图里中文是绝对禁止项，但原图局部本身可能是好图：先尝试擦字保留图片，
    擦完仍检出中文由调用方决定是否丢弃。任何异常都原样返回（不阻断出图）。
    """
    boxes = detect_chinese_boxes(content)
    if not boxes:
        return content, 0
    try:
        # pad_ratio 允许放大到 3.0：1688 常见的「火焰/圆圈贴图 + 中文卖点」里，
        # 文字只占贴图中心一小块，按文字框外扩数倍才能把整张贴图一起 inpaint 掉。
        pad = max(0.0, min(3.0, float(pad_ratio)))
    except (TypeError, ValueError):
        pad = 0.18
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(content)) as opened:
            image = opened.convert("RGB")
        array = np.array(image)
        height, width = array.shape[:2]
        mask = np.zeros((height, width), dtype=np.uint8)
        for x0, y0, x1, y1 in boxes:
            pad_x = max(3, int((x1 - x0) * pad))
            pad_y = max(3, int((y1 - y0) * pad))
            left = max(0, x0 - pad_x)
            top = max(0, y0 - pad_y)
            right = min(width, x1 + pad_x)
            bottom = min(height, y1 + pad_y)
            if right > left and bottom > top:
                mask[top:bottom, left:right] = 255
        if not mask.any():
            return content, 0
        cleaned = cv2.inpaint(
            cv2.cvtColor(array, cv2.COLOR_RGB2BGR),
            mask,
            max(3, int(min(width, height) * 0.01)),
            cv2.INPAINT_TELEA,
        )
        output = Image.fromarray(cv2.cvtColor(cleaned, cv2.COLOR_BGR2RGB))
        buffer = io.BytesIO()
        output.save(buffer, format="PNG")
        return buffer.getvalue(), len(boxes)
    except Exception:
        return content, 0


def ocr_diagnostics() -> dict[str, Any]:
    """OCR 工具链就绪状态（供引擎状态接口展示）。"""
    engine = _get_engine()
    if engine is None:
        return {"ready": False, "reason": _ENGINE_ERROR or "rapidocr not available"}
    return {"ready": True, "backend": "rapidocr_onnxruntime"}
