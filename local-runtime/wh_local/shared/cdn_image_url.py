"""CDN 图片地址归一化：把缩略图管道地址提升为原图地址。

采集插件从页面 DOM 抓到的图片地址常带 CDN 实时缩图管道，例如 Temu/kwcdn 的
``?imageMogr2/format/avif/quality/10/thumbnail/50x9999%3E``（实测只返回 50x50 AVIF）和
``?imageView2/2/w/180/q/70``。这类管道不参与鉴权与业务语义，去掉后同一个文件名就是
清晰原图（实测 800x800 JPEG）。采纳入库与预览下载都必须在用图之前归一化，否则存进
草稿的 SKU 图只有几十像素，前端放大显示必然发糊。

纯标准库实现，无业务依赖，供 data_collection 与 product_processing 共用。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


def is_cdn_thumbnail_query(query: str) -> bool:
    """查询串是否为纯 CDN 缩略管道（可安全丢弃、取回原图）。

    带 ``&``/``=`` 的查询串（如 OSS 签名 ``x-oss-*``/``Expires``）一律不动，
    避免破坏鉴权语义。
    """
    text = str(query or "").strip()
    if not text or "&" in text or "=" in text:
        return False
    lowered = text.lower()
    return lowered.startswith(("imagemogr2/", "imageview2/"))


def normalize_image_url(value: Any) -> str:
    """把带 CDN 缩略参数的图片地址提升为原图规格。

    - ``imageMogr2/...``：丢弃整段查询串（同源原图为原始尺寸）。
    - ``imageView2/...``：仅 kwcdn 改写为 ``imageView2/2/w/1200/q/90``（原图过大时取 1200px），
      其他站点保持原样以免拼坏不认识的参数语义。
    """
    text = str(value or "").strip()
    if not text:
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    query = parts.query or ""
    if not is_cdn_thumbnail_query(query):
        return text
    if query.lower().startswith("imageview2/"):
        hostname = str(parts.hostname or "").lower()
        if not hostname.endswith("kwcdn.com"):
            return text
        return parts._replace(query="imageView2/2/w/1200/q/90").geturl()
    return parts._replace(query="").geturl()


__all__ = ["is_cdn_thumbnail_query", "normalize_image_url"]
