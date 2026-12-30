"""原链接详情图复用：取素材 + 中文卖点英译。

职责（「原始详情图复用」1+3+4 块的取素材层）：
    1. 下载 ``source_detail_image_urls``（限量、去重、最小边过滤）；
    3. OCR 提取详情图上的中文卖点 → 文本模型翻译压缩成 3 条英文 ``(label, note)``，
       注入细节图，不再从零编文案；
    4. 挑出可复用的真实场景图（无中文，或按文字框裁掉中文区域的正方形），
       连同英文识图描述一起交给 ``compose_scene(inserts=...)`` 做圆形画中画。

本模块只负责「取素材 + 出英文」，不拼图。硬约束：返回的所有文案都是纯英文，
任何含中文的卖点在清洗阶段就会被丢弃——成品图不能出现中文。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Sequence

from PIL import Image

from .dimension_source_reuse import is_dimension_image

_MIN_EDGE = 300  # 与生图参考图门槛一致：低于它的缩略图拼进 1600 画布会糊
_MAX_DOWNLOAD = 8
_MAX_SCENE = 3
_MAX_POINTS = 14  # 送翻译的中文行上限，避免提示词过长
_VISION_IMAGES = 6

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LETTER_RE = re.compile(r"[A-Za-z]")
_NUMBER_JUNK_RE = re.compile(r"^[\d\s\-—~～/.,，。%×xX*]+$")


@dataclass(frozen=True)
class DetailSourcePack:
    """一次详情图取素材的结果。"""

    # 3 条英文卖点 (label, note)，已保证纯英文；空表示没提取到可用中文卖点
    selling_points: tuple[tuple[str, str], ...] = ()
    # 可复用场景图 (图片字节, 英文识图描述)；描述为空时由拼图层用套装场景句兜底
    scene_shots: tuple[tuple[bytes, str], ...] = ()
    notes: tuple[str, ...] = ()


# ─────────────────────────────────────────────────────────────────────────────
# 图片基础工具
# ─────────────────────────────────────────────────────────────────────────────
def _image_size(content: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(content)) as opened:
            return opened.size
    except Exception:  # noqa: BLE001 - 坏图直接跳过
        return None


def _aspect_ok(content: bytes) -> bool:
    """场景图只接受接近方形的照片；超长详情条拼成圆形画中画会只剩一条色带。"""
    size = _image_size(content)
    if size is None:
        return False
    width, height = size
    if min(width, height) < _MIN_EDGE:
        return False
    ratio = max(width, height) / max(1, min(width, height))
    return ratio <= 2.0


def _data_url(content: bytes) -> str:
    """视觉识别用的压缩图：长边压到 1024，JPEG 85，控制多图请求体。"""
    try:
        with Image.open(io.BytesIO(content)) as opened:
            frame = opened.convert("RGB")
            if max(frame.size) > 1024:
                scale = 1024 / float(max(frame.size))
                frame = frame.resize(
                    (max(1, int(frame.width * scale)), max(1, int(frame.height * scale))),
                    Image.LANCZOS,
                )
            buffer = io.BytesIO()
            frame.save(buffer, format="JPEG", quality=85, optimize=True)
            payload = buffer.getvalue()
    except Exception:  # noqa: BLE001 - 编不出 JPEG 就退回原字节
        payload = content
    return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")


def _load_json(text: str) -> object | None:
    """从模型回复里抠出第一个 JSON 对象/数组（容忍 ```json 围栏与前后废话）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer)
        if start < 0 or end <= start:
            continue
        try:
            return json.loads(raw[start : end + 1])
        except (TypeError, ValueError):
            continue
    return None


def _english(value: object, *, max_words: int) -> str:
    """清洗成纯英文短句：去掉中文/符号噪声，限制词数（成品图只允许拉丁字符）。"""
    text = re.sub(r"[^A-Za-z0-9\s&/+%.,'\-]", " ", str(value or ""))
    words = [word for word in text.split() if _LETTER_RE.search(word)]
    if len(words) > max_words:
        words = words[:max_words]
    return " ".join(words).strip(" ,.;:-")


# ─────────────────────────────────────────────────────────────────────────────
# 下载与 OCR
# ─────────────────────────────────────────────────────────────────────────────
def _download_all(urls: Sequence[str]) -> list[bytes]:
    from wh_local.data_collection.public_image_fetch import fetch_public_image  # noqa: PLC0415

    def fetch(url: str) -> bytes:
        try:
            return bytes(fetch_public_image(url, timeout_seconds=12.0).content)
        except Exception:  # noqa: BLE001 - 单张失败不影响其它图
            return b""

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(urls)))) as pool:
        blobs = list(pool.map(fetch, urls))
    seen: set[str] = set()
    keep: list[bytes] = []
    for blob in blobs:
        if not blob:
            continue
        digest = hashlib.sha1(blob).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        size = _image_size(blob)
        if size is None or min(size) < _MIN_EDGE:
            continue
        keep.append(blob)
        if len(keep) >= _MAX_DOWNLOAD:
            break
    return keep


def _ocr_contents(contents: Sequence[bytes]) -> list[tuple[tuple[str, ...] | None, tuple[str, ...]]]:
    """OCR 每张详情图：返回 (全部文本行|None, 其中的中文行)。None 表示 OCR 不可用。"""
    from ..infrastructure.ocr_gate import recognize_text  # noqa: PLC0415

    def one(content: bytes) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
        try:
            lines = recognize_text(content)
        except Exception:  # noqa: BLE001
            lines = None
        if lines is None:
            return None, ()
        normalized = [" ".join(str(raw or "").split()) for raw in lines]
        normalized = [line for line in normalized if line]
        chinese = tuple(
            line
            for line in normalized
            if _CJK_RE.search(line) and not _NUMBER_JUNK_RE.match(line)
        )
        return tuple(normalized), chinese

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(contents)))) as pool:
        return list(pool.map(one, contents))


# ─────────────────────────────────────────────────────────────────────────────
# 一次多图视觉：类型 / 是否有人脸 / 英文识图描述
# ─────────────────────────────────────────────────────────────────────────────
_VISION_PROMPT = (
    "You are classifying images cropped from an e-commerce product detail page.\n"
    "For EACH image above, in the same order, decide:\n"
    '- kind: "size_chart" (dimension drawing or size table), "copy" (poster made mainly of '
    'text / marketing copy or selling points), "scene" (real-life photo showing the product '
    'in use or in a lifestyle setting), or "other".\n'
    "- has_person: true only when a real human face is clearly visible.\n"
    "- caption: at most 12 English words describing what the image shows; never copy or "
    'translate any text printed in the image, never output brand names. Use "none" when the '
    "kind is not scene.\n"
    'Return STRICT JSON only: {"images":[{"index":1,"kind":"scene","has_person":false,'
    '"caption":"..."}]}'
)


def _scene_meta(contents: Sequence[bytes]) -> list[dict[str, object]] | None:
    """一次多图视觉调用；失败返回 None（调用方退回规则判定）。"""
    if not contents:
        return []
    from ..doubao_ark import DoubaoArkClient  # noqa: PLC0415

    message_content: list[dict[str, object]] = [
        {"type": "image_url", "image_url": {"url": _data_url(content)}}
        for content in contents[:_VISION_IMAGES]
    ]
    message_content.append({"type": "text", "text": _VISION_PROMPT})
    try:
        text = DoubaoArkClient(usage_kind="vision").complete(
            [{"role": "user", "content": message_content}],
            timeout=45.0,
        )
    except Exception:  # noqa: BLE001 - 视觉失败按规则兜底
        return None
    payload = _load_json(text)
    if isinstance(payload, dict):
        payload = payload.get("images")
    if not isinstance(payload, list):
        return None
    result: list[dict[str, object]] = []
    for item in payload[:_VISION_IMAGES]:
        if not isinstance(item, dict):
            result.append({})
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in {"size_chart", "copy", "scene", "other"}:
            kind = ""
        caption = _english(item.get("caption"), max_words=12)
        if caption.lower() == "none":
            caption = ""
        result.append(
            {"kind": kind, "has_person": bool(item.get("has_person")), "caption": caption}
        )
    return result


# ─────────────────────────────────────────────────────────────────────────────
# 中文卖点 → 3 条英文 (label, note)
# ─────────────────────────────────────────────────────────────────────────────
_TRANSLATE_PROMPT = (
    "You convert Chinese e-commerce selling points into English labels for a product "
    "detail graphic.\n"
    "Translate faithfully, then compress: keep only factual, verifiable benefits; never "
    "invent claims or numbers.\n"
    'Return STRICT JSON only: {"points":[{"label":"<=3 words, Title Case",'
    '"note":"<=12 words, factual benefit"}]}\n'
    "Exactly 3 points, ordered by selling importance. English only: no Chinese characters, "
    "no pinyin, no brand names, no emoji."
)


def _translate_points(
    chinese_lines: Sequence[str], *, title: str, category: str
) -> tuple[tuple[str, str], ...]:
    if not chinese_lines:
        return ()
    from ..doubao_ark import DoubaoArkClient  # noqa: PLC0415

    sale_text = "\n".join(f"- {line}" for line in chinese_lines[:_MAX_POINTS])
    prompt = (
        f"Product title: {str(title or '').strip() or '(unknown)'}\n"
        f"Category: {str(category or '').strip() or '(unknown)'}\n"
        f"Chinese selling points from the original detail images:\n{sale_text}\n\n"
        f"{_TRANSLATE_PROMPT}"
    )
    try:
        text = DoubaoArkClient().complete(
            [{"role": "user", "content": prompt}], timeout=45.0
        )
    except Exception:  # noqa: BLE001 - 翻译失败就用拼图层的内置英文短句
        return ()
    payload = _load_json(text)
    if isinstance(payload, dict):
        payload = payload.get("points")
    if not isinstance(payload, list):
        return ()
    points: list[tuple[str, str]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        label = _english(item.get("label"), max_words=4)
        note = _english(item.get("note"), max_words=14)
        if label and note:
            points.append((label, note))
        if len(points) >= 3:
            break
    return tuple(points)


# ─────────────────────────────────────────────────────────────────────────────
# 场景图去中文：优先用无字图，有中文时裁一个不含文字的正方形
# ─────────────────────────────────────────────────────────────────────────────
def _box_intersects(
    first: tuple[int, int, int, int], second: tuple[int, int, int, int], pad: int = 4
) -> bool:
    return not (
        first[2] + pad <= second[0]
        or second[2] + pad <= first[0]
        or first[3] + pad <= second[1]
        or second[3] + pad <= first[1]
    )


def _crop_text_out(content: bytes) -> bytes | None:
    """截掉含中文的区域：返回不含文字框的正方形；做不到返回 None。"""
    from ..infrastructure.ocr_gate import detect_chinese_boxes  # noqa: PLC0415

    boxes = detect_chinese_boxes(content)
    if boxes is None:  # OCR 不可用：无法保证无字，宁可不复用
        return None
    if not boxes:
        return content
    try:
        with Image.open(io.BytesIO(content)) as opened:
            image = opened.convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    width, height = image.size
    side = min(width, height)
    if side < _MIN_EDGE:
        return None
    # 四角 + 中心五个候选窗口里找第一个完全避开文字框的；优先中心。
    origins = [
        ((width - side) // 2, (height - side) // 2),
        (0, height - side),
        (0, 0),
        (width - side, height - side),
        (width - side, 0),
    ]
    for left, top in origins:
        window = (left, top, left + side, top + side)
        if not any(_box_intersects(window, box) for box in boxes):
            square = image.crop(window)
            buffer = io.BytesIO()
            square.save(buffer, format="JPEG", quality=88, optimize=True)
            return buffer.getvalue()
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────────────────────
def prepare_detail_sources(
    urls: Sequence[str] | None,
    *,
    title: str,
    category: str = "",
    ai_notes: list[str] | None = None,
) -> DetailSourcePack:
    """下载详情图 → 分类 → 中文卖点英译 → 可复用场景图。

    任何一步失败都降级为空结果，绝不影响主出图链路；耗时由「并行下载 + 视觉与
    OCR 同时跑 + 30-45s 单次调用超时」控制。
    """
    cleaned = list(
        dict.fromkeys(
            str(url or "").strip()
            for url in (urls or [])
            if str(url or "").strip().lower().startswith(("http://", "https://"))
        )
    )[:_MAX_DOWNLOAD]
    if not cleaned:
        return DetailSourcePack(notes=("detail-source:no-urls",))

    contents = _download_all(cleaned)
    if not contents:
        return DetailSourcePack(notes=("detail-source:no-download",))

    # 场景候选（接近方形的图）先送视觉，与 OCR 并行，节省一次串行等待。
    candidate_index = [index for index, content in enumerate(contents) if _aspect_ok(content)]
    vision_future = None
    vision_pool = None
    if candidate_index:
        vision_pool = ThreadPoolExecutor(max_workers=1)
        from contextvars import copy_context  # noqa: PLC0415

        vision_future = vision_pool.submit(
            copy_context().run,
            _scene_meta,
            [contents[index] for index in candidate_index[:_VISION_IMAGES]],
        )
    try:
        ocr = _ocr_contents(contents)
        ocr_available = any(lines is not None for lines, _ in ocr)

        chinese_lines: list[str] = []
        for (lines, chinese), content in zip(ocr, contents):
            if lines is None:
                continue
            if is_dimension_image(list(lines)):
                continue  # 尺寸图不参与卖点提取
            for line in chinese:
                if line not in chinese_lines:
                    chinese_lines.append(line)

        selling_points = _translate_points(chinese_lines, title=title, category=category)

        meta: list[dict[str, object]] | None = None
        if vision_future is not None:
            try:
                meta = vision_future.result()
            except Exception:  # noqa: BLE001
                meta = None
    finally:
        if vision_pool is not None:
            vision_pool.shutdown(wait=False)

    # ── 场景图挑选 ──
    scene_shots: list[tuple[bytes, str]] = []
    for order, index in enumerate(candidate_index):
        if len(scene_shots) >= _MAX_SCENE:
            break
        lines, chinese = ocr[index]
        if lines is None:
            continue  # OCR 不可用时无法确认无字，不复用
        info = meta[order] if meta and order < len(meta) and meta[order] else {}
        kind = str(info.get("kind") or "")
        if info.get("has_person"):
            continue
        if kind and kind != "scene":
            continue
        if not kind and not (ocr_available and not chinese):
            # 视觉失败时的规则兜底：只收完全没有中文的图
            continue
        cropped = _crop_text_out(contents[index])
        if cropped is None:
            continue
        caption = str(info.get("caption") or "")
        scene_shots.append((cropped, caption))

    notes = (
        f"detail-source:images={len(contents)}/scenes={len(scene_shots)}"
        f"/points={len(selling_points)}/vision={'ok' if meta is not None else 'fallback'}"
    )
    if ai_notes is not None:
        ai_notes.append(notes)
    return DetailSourcePack(
        selling_points=selling_points,
        scene_shots=tuple(scene_shots),
        notes=(notes,),
    )
