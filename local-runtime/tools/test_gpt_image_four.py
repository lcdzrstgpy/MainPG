"""四出图测试：走 gptcoming 中转，4 张 4K 独立图（不拼四宫格、不切分）。

与现网豆包链路完全独立，只用于对比画质/分辨率/提示词上限。

三种模式：
- variants     一份提示词 + n=4，得到 4 个变体（用于挑最佳主图）。
- roles-single 一次请求，提示词里写清 4 个 role，n=4，期望 4 张不同用途图。
- roles-multi  4 次调用，每次一份 role 提示词，得到主图/细节/场景/尺寸四张不同图。

用法（在 local-runtime 目录下）::

    set WH_GPTOPT_API_KEY=sk-xxxx
    python tools/test_gpt_image_four.py --draft 278 --mode roles-multi
    python tools/test_gpt_image_four.py --draft 278 --mode roles-single
    python tools/test_gpt_image_four.py --draft 278 --mode variants --size 2880x2880
    python tools/test_gpt_image_four.py --ref a.jpg,b.png --prompt "..." --size 2880x2880

参考图既支持本地文件，也支持 http(s) URL；都会转成 base64 data URI 上传，
与 app 内「商品原图作参考」的实际用法一致。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

API_BASE = "https://api.gptcoming.cn/v1"
# 该 key 白名单里最便宜的两档（各分辨率均 ¥0.015/张，4K 也 ≤ ¥0.02）。
DEFAULT_MODEL = "gpt-image-2.6-flare-稳定"
DEFAULT_SIZE = "2880x2880"
DEFAULT_N = 4
UNIT_PRICE = 0.015  # 仅用于回显预估；以平台实际扣费为准

_DB = Path(__file__).resolve().parents[1] / "outputs" / "wh-local" / "workbench.sqlite3"

_KEEP = (
    "Keep the product exactly as shown in the reference images: identical shape, color, "
    "material, logo, text and details. Do not redesign or alter the product. "
    "No text, no watermark, no border, no collage, no grid."
)

# (key, 中文名, 英文 role 描述)
ROLES: list[tuple[str, str, str]] = [
    (
        "main",
        "主图",
        "Hero e-commerce main image: the whole product centered on a clean seamless pure-white "
        "studio background, soft even studio lighting, subtle natural contact shadow, razor-sharp "
        "focus, high detail, square 1:1 composition.",
    ),
    (
        "detail",
        "细节图",
        "Extreme macro close-up of the product's key material and craft details (texture, stitching, "
        "finish, hardware), shallow depth of field, soft directional light, crisp micro detail, "
        "square 1:1 composition.",
    ),
    (
        "scene",
        "场景图",
        "Lifestyle in-use scene: the product in its real environment, natural daylight, realistic "
        "context and props, cinematic but true-to-product color, square 1:1 composition.",
    ),
    (
        "scale",
        "尺寸图",
        "Scale reference image: the product held in a human hand or placed next to a common everyday "
        "object, so its real size is obvious; clean neutral background, soft light, square 1:1 "
        "composition.",
    ),
]

_DEFAULT_PROMPT = (
    "Professional e-commerce product photo of {name}. {keep} "
    "Place it on a clean seamless white studio background with soft even lighting and a subtle "
    "natural shadow. Sharp focus, high detail, centered, square composition."
)


def _load_draft(draft_id: int, limit: int) -> tuple[str, list[str]]:
    con = sqlite3.connect(str(_DB))
    con.row_factory = sqlite3.Row
    try:
        draft = con.execute(
            "select product_name, title, image_path from product_processing_drafts where id = ?",
            (draft_id,),
        ).fetchone()
        if draft is None:
            raise SystemExit(f"草稿 {draft_id} 不存在")
        rows = con.execute(
            "select local_path, url from product_processing_source_images"
            " where product_draft_id = ? order by id limit ?",
            (draft_id, limit),
        ).fetchall()
    finally:
        con.close()
    name = (draft["product_name"] or draft["title"] or "").strip()
    refs: list[str] = []
    for row in rows:
        local = (row["local_path"] or "").strip()
        url = (row["url"] or "").strip()
        if local and Path(local).is_file():
            refs.append(local)
        elif url:
            refs.append(url)
    if not refs and (draft["image_path"] or "").strip():
        refs.append(draft["image_path"].strip())
    return name, refs


def _to_data_uri(source: str) -> str:
    if source.startswith("data:"):
        return source
    if source.lower().startswith(("http://", "https://")):
        resp = requests.get(source, timeout=120)
        resp.raise_for_status()
        raw = resp.content
        mime = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
    else:
        path = Path(source)
        raw = path.read_bytes()
        ext = path.suffix.lower().lstrip(".")
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def _probe_size(raw: bytes) -> tuple[int, int] | None:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        import struct

        width, height = struct.unpack(">II", raw[16:24])
        return int(width), int(height)
    try:
        from io import BytesIO

        from PIL import Image

        return Image.open(BytesIO(raw)).size
    except Exception:
        return None


def _request_images(
    *,
    key: str,
    model: str,
    prompt: str,
    size: str,
    n: int,
    images: list[str],
    out_dir: Path,
    prefix: str,
) -> tuple[list[dict], float]:
    payload = {"model": model, "prompt": prompt, "size": size, "n": n, "image": images}
    started = time.time()
    resp = requests.post(
        f"{API_BASE}/images/generations",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=600,
    )
    elapsed = time.time() - started
    print(f"[{prefix}] HTTP {resp.status_code}  {elapsed:.1f}s")
    if resp.status_code != 200:
        print(f"[{prefix}] {resp.text[:1200]}")
        return [], elapsed

    data = resp.json().get("data") or []
    results: list[dict] = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            continue
        if item.get("b64_json"):
            raw = base64.b64decode(item["b64_json"])
            src = "b64"
        elif item.get("url"):
            raw = requests.get(item["url"], timeout=180).content
            src = item["url"]
        else:
            continue
        suffix = "" if len(data) == 1 else f"_{index}"
        target = out_dir / f"{prefix}{suffix}.png"
        target.write_bytes(raw)
        dims = _probe_size(raw)
        results.append({"role": prefix, "index": index, "file": str(target), "bytes": len(raw), "dims": dims, "source": src})
        print(f"  [{prefix}{suffix}] {target.name}  {len(raw) / 1024 / 1024:.2f}MB  {dims}")
    return results, elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description="gptcoming 四出图测试（4 张 4K，不切分）")
    parser.add_argument("--draft", type=int, default=0, help="从该草稿取商品原图作参考图")
    parser.add_argument("--ref", default="", help="逗号分隔的参考图（本地路径或 http URL）")
    parser.add_argument("--prompt", default="", help="自定义提示词（variants 模式，或覆盖所有 role）")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--size", default=DEFAULT_SIZE, help="如 2880x2880 / 1024x1024")
    parser.add_argument("--n", type=int, default=DEFAULT_N, help="variants / roles-single 的单次出图数")
    parser.add_argument("--mode", choices=["variants", "roles-single", "roles-multi"], default="variants")
    parser.add_argument("--max-refs", type=int, default=4, help="最多上传几张参考图")
    parser.add_argument("--out", default="", help="输出目录，默认 _tmp_four/draft_<id>_<mode>_<ts>")
    parser.add_argument("--key", default="", help="API key；默认读环境变量 WH_GPTOPT_API_KEY")
    args = parser.parse_args()

    key = args.key or os.environ.get("WH_GPTOPT_API_KEY", "").strip()
    if not key:
        raise SystemExit("缺少 API key：用 --key 或设置环境变量 WH_GPTOPT_API_KEY")

    name = ""
    if args.ref:
        refs = [item.strip() for item in args.ref.split(",") if item.strip()]
    elif args.draft:
        name, refs = _load_draft(args.draft, args.max_refs)
    else:
        raise SystemExit("需要 --draft 或 --ref")
    if not refs:
        raise SystemExit("没有可用的参考图")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) if args.out else Path("_tmp_four") / f"draft_{args.draft or 'ref'}_{args.mode}_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"模式   : {args.mode}")
    print(f"模型   : {args.model}")
    print(f"尺寸   : {args.size}")
    print(f"参考图 : {len(refs)} 张")
    print(f"输出   : {out_dir}")

    images = [_to_data_uri(ref) for ref in refs]
    all_results: list[dict] = []
    started = time.time()

    if args.mode == "roles-multi":
        prompts = {
            role_key: (args.prompt.strip() or f"Professional e-commerce {role_label} photo of {name or 'the product'}. {role_desc} {_KEEP}")
            for role_key, role_label, role_desc in ROLES
        }
        with ThreadPoolExecutor(max_workers=len(ROLES)) as pool:
            futures = [
                pool.submit(
                    _request_images,
                    key=key,
                    model=args.model,
                    prompt=prompts[role_key],
                    size=args.size,
                    n=1,
                    images=images,
                    out_dir=out_dir,
                    prefix=role_key,
                )
                for role_key, _, _ in ROLES
            ]
            for future in futures:
                results, _ = future.result()
                all_results.extend(results)
        estimated = UNIT_PRICE * len(all_results)
    elif args.mode == "roles-single":
        role_lines = "\n".join(
            f"{index}. {role_label} ({role_key}): {role_desc}" for index, (role_key, role_label, role_desc) in enumerate(ROLES, start=1)
        )
        prompt = args.prompt.strip() or (
            f"Generate 4 DIFFERENT e-commerce images of {name or 'the product'}, one for each role below. "
            f"{_KEEP}\n{role_lines}"
        )
        results, _ = _request_images(
            key=key, model=args.model, prompt=prompt, size=args.size, n=args.n,
            images=images, out_dir=out_dir, prefix="out",
        )
        all_results.extend(results)
        estimated = UNIT_PRICE * len(all_results)
    else:
        prompt = args.prompt.strip() or _DEFAULT_PROMPT.format(name=name or "the product", keep=_KEEP)
        results, _ = _request_images(
            key=key, model=args.model, prompt=prompt, size=args.size, n=args.n,
            images=images, out_dir=out_dir, prefix="out",
        )
        all_results.extend(results)
        estimated = UNIT_PRICE * len(all_results)

    total = time.time() - started
    summary = {
        "mode": args.mode,
        "model": args.model,
        "size": args.size,
        "refs": refs,
        "n": args.n,
        "elapsed_s": round(total, 1),
        "estimated_cost_cny": round(estimated, 3),
        "results": all_results,
    }
    (out_dir / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完成：{len(all_results)} 张，{total:.1f}s，预估 ¥{estimated:.3f}，明细见 {out_dir / 'result.json'}")


if __name__ == "__main__":
    main()
