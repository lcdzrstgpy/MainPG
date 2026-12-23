"""营销图生成管线：分块生成 → 确定性拼版。

2026-11-24 重构：不再让模型"一张图里画出全部内容"。每张营销图 = 若干块：

    block(hero)      整机主图（产品参考 → Pro）
    block(detail×N)  功能细节微距（产品参考 + 短词 → Pro）
    排版块            标题/标签/编号/圆圈/卡片（本地排版层，零失真）

模板只是块的组合 + 一个排版函数。所有块都用 Pro 档（失败自动落 flash），
任何块失败都不拖垮整张图：缺块时版式自动降级（少画几个圈、少放几卡）。
"""

from __future__ import annotations

from contextvars import copy_context
from dataclasses import dataclass, field
from typing import Any, Callable

from .premium_composer import (
    CANVAS_SIZE,
    MarketingCopy,
    compose_band_skeleton,
    compose_callout_ring,
    compose_feature_cards,
    compose_feature_strip,
    compose_marketing_image,
    compose_material_macro,
    compose_set_cards,
    compose_set_flow,
    compose_set_value,
    enrich_piece_label,
)
from .detail_specs import (
    DetailSpec,
    build_detail_prompt_from_spec,
    crop_reference_bytes,
    detail_crop_usable,
    fallback_detail_specs,
    lift_detail_exposure,
    png_data_url,
    specs_from_callout_parts,
)
from .marketing_gen import build_prompt


def _product_bbox_ratios(hero: bytes) -> tuple[float, float, float, float] | None:
    """商品在 hero 中的包围盒：优先抠图蒙版，失败退回画面启发式。"""
    if not hero:
        return None
    try:
        from .dimension_source_reuse import subject_bbox_ratios  # noqa: PLC0415

        bbox = subject_bbox_ratios(hero)
    except Exception:  # noqa: BLE001
        bbox = None
    if bbox:
        return bbox
    try:
        from .premium_composer import content_bbox_ratios  # noqa: PLC0415

        return content_bbox_ratios(hero)
    except Exception:  # noqa: BLE001
        return None


@dataclass
class BlockPlan:
    """一张营销图的块计划。"""

    template: str
    hero: bool = True
    details: int = 0              # 需要的细节微距块数量（0 = 不要）
    label: str = ""
    # hero 候选数：2 张择优够用（省钱：省 1/3 生图）；标准档 QC 失败还有 Pro
    # 补救通道兜底。白底主图 1 张即可，省掉择优。
    candidates: int = 2


PLANS: dict[str, BlockPlan] = {
    "headline_hero": BlockPlan("headline_hero", hero=True, details=0, label="大字卖点"),
    "action_proof": BlockPlan("action_proof", hero=True, details=0, label="细节特写"),
    "icon_grid": BlockPlan("icon_grid", hero=True, details=0, label="功能图标网格"),
    "material_strip": BlockPlan("material_strip", hero=True, details=0, label="材质适用条"),
    "use_cases": BlockPlan("use_cases", hero=True, details=0, label="场景应用"),
    "side_rail": BlockPlan("side_rail", hero=True, details=0, label="侧栏卖点"),
    # 合并版式：同一组视觉部位坐标驱动主图编号引线与 2×2 细节裁切/标签。
    "feature_cards": BlockPlan("feature_cards", hero=True, details=4, label="细节标注"),
    "feature_strip": BlockPlan("feature_strip", hero=True, details=4, label="功能横条"),
    # A+ 信息图：图 A 卖点+利益点+2×2 场景卡；图 B 细节清单+编号引线+尺寸。
    # 细节卡 3 张（2026-12-04 用户口径：细节图只生成 3 次，卡片区按实际张数自适应）。
    "infographic_hero": BlockPlan("infographic_hero", hero=True, details=3, label="信息图·卖点场景"),
    "infographic_details": BlockPlan("infographic_details", hero=True, details=0, label="使用场景图"),
    # 材质工艺：真实证据裁切只作参考图与标签锚点，主视觉由 AI 生成微距质感图。
    "material_macro": BlockPlan("material_macro", hero=True, details=3, label="材质工艺", candidates=2),
    # 套装专属版式：全家福 / 套装清单 / 件件一卡 / 组合价值 / 协同流程，按套装
    # 买家的 5 个问题各司其职。依赖本地合成 hero 的件数据；服务层在合成失败时
    # 会降级成对应的单件孪生版式。
    "set_family": BlockPlan("set_family", hero=True, details=0, label="全家福"),
    # 场景实拍：套装在真实环境里使用（listing 里最抓人的一张）。
    "set_scene": BlockPlan("set_scene", hero=True, details=0, label="场景实拍"),
    "set_lineup": BlockPlan("set_lineup", hero=True, details=8, label="套装清单"),
    "set_cards": BlockPlan("set_cards", hero=False, details=8, label="件件一卡"),
    "set_value": BlockPlan("set_value", hero=True, details=8, label="组合价值"),
    "set_flow": BlockPlan("set_flow", hero=False, details=8, label="协同流程"),
    # 白底主图：不叠任何文字，生成后本地抠图 → 纯白 1:1，兼作尺寸画布底图。
    "white_main": BlockPlan("white_main", hero=True, details=0, label="白底主图", candidates=1),
}


def plan_for(template: str) -> BlockPlan:
    return PLANS.get(str(template or ""), PLANS["headline_hero"])



def render_hero_block(
    plan: BlockPlan,
    *,
    copy: MarketingCopy | None,
    refs: list[str],
    render: Callable[[str, list[str], int], bytes],
    category_id: str = "",
    category_seed: int = 0,
    subject: str = "",
    instructions: str = "",
    skeleton: str = "",
    set_count: int = 1,
    pose: str = "",
    style_template: str = "auto",
    hero_override: bytes | None = None,
    skip_hero: bool = False,
    ai_notes: list[str] | None = None,
) -> bytes:
    """渲染（或直接返回）hero 块。并行预渲染与串行路径共用这一份逻辑。

    ``skip_hero``：预渲染已尝试但失败时置真——不再重复生图（那是白花钱）。
    ``ai_notes``：异常留痕用。静默 except 会让代码错误伪装成「模型没出图」
    （2026-12-05：NameError 被吞，连烧 3 轮几十张图才发现）。
    """
    if not plan.hero:
        return b""
    # 预渲染已有图就直接复用（分支必须放在生图之前）：2026-12-04 之前的重构把
    # 这段漏了，导致预渲染出的 hero 在循环里又被重画一遍——每个商品白烧 4 张图。
    if hero_override:
        return hero_override
    if skip_hero:
        return b""
    prompt_skeleton = "" if plan.template.startswith("infographic_") else skeleton
    try:
        return render(
            build_prompt(
                plan.template,
                category_id,
                category_seed,
                subject=subject,
                instructions=instructions,
                skeleton=prompt_skeleton,
                set_count=set_count,
                pose=pose,
                style_template=style_template,
            ),
            refs,
            max(1, int(plan.candidates)),
        )
    except Exception as exc:  # noqa: BLE001
        if ai_notes is not None:
            ai_notes.append(
                f"marketing:hero-error:{plan.template}:"
                f"{type(exc).__name__}:{str(exc)[:80]}"
            )
        return b""


def render_blocks(
    *,
    plan: BlockPlan,
    copy: MarketingCopy,
    refs: list[str],
    render: Callable[[str, list[str], int], bytes],
    specs_factory: Callable[[bytes], list[DetailSpec]] | None = None,
    detail_mode: str = "crop",
    category_id: str = "",
    category_seed: int = 0,
    subject: str = "",
    instructions: str = "",
    skeleton: str = "",
    set_count: int = 1,
    pose: str = "",
    hero_override: bytes | None = None,
    detail_images: list[tuple[bytes, str]] | None = None,
    verified_detail_images: bool = False,
    selling_details: bool = False,
    material_cards: list[tuple[bytes, str]] | None = None,
    detail_render: Callable[[bytes, str], bytes] | None = None,
    style_template: str = "auto",
    skip_hero: bool = False,
    ai_notes: list[str] | None = None,
) -> dict[str, Any]:
    """按计划生成块：hero + 细节。``render(prompt, refs)`` 由调用方注入（含 Pro 回落）。

    ``category_id``：商品大类 id（hand_tools / apparel_accessories …），命中时在
    hero 与细节提示词里追加该品类的表面/光线片段；为空则保持旧行为。

    ``subject`` / ``instructions``：视觉确认的主体与操作者注意点，原样写进 hero
    提示词，保证模型画的就是这个商品、并遵守注意点。

    ``skeleton``：本次排版用的结构（S1-S4）。生图提示词会按结构预留文字区，
    否则排版层只能把字缩小。为空时保持旧构图。

    ``specs_factory(hero_bytes)`` 可选：拿到主图后返回结构化的细节描述（含裁剪框）。
    ``detail_render`` 用真实裁片生成 AI 细节；卖点场景图（``selling_details``）已验收
    卡片不足 2 张时，会沿严格补图链路补足（真实部位裁片 + 同风格重绘；重绘失败用
    真实裁片兜底，无可用部位坐标时按商品区域切段兜底），最终仍至少保留 1 张可靠卡。

    ``detail_mode``：
    - ``crop``（默认）：细节块**直接裁切主图**，不再交给模型重画——像素级保真，
      零畸形，且省掉 N 次生图调用。裁剪不可用时自动退回 ``generate``。
    - ``generate``：用「部位 + 动作 + 构图 + 必须/禁止」的提示词重画，并把裁剪图
      作为第一张参考（比旧版只给营销短词好，但仍有重绘幻觉风险）。
    没有 ``specs_factory`` 时一律退回旧的「营销短词」提示词，行为不变。
    """
    blocks: dict[str, Any] = {
        "hero": b"",
        "details": [],
        "category_id": category_id,
        # 内容模块种子（商品标题 crc32）：同一商品稳定、不同商品不同。
        "variant_seed": int(category_seed or 0),
    }
    if plan.template == "infographic_hero":
        # 严格模式接受已验证的独立详情图，否则至少生成一张真实细节图。
        blocks["strict_details"] = callable(detail_render) or verified_detail_images
        blocks["generated_detail_count"] = 0
        blocks["crop_fallback_detail_count"] = 0
    if plan.template == "material_macro":
        # 材质版式只接受已过证据门槛的真实裁切；空列表必须保持为空。
        blocks["details"] = [
            (content, str(label or "").strip())
            for content, label in list(material_cards or [])[: plan.details]
            if content and str(label or "").strip()
        ]
        blocks["detail_source"] = "material-source" if blocks["details"] else "material-missing"
        if not blocks["details"]:
            # 无真实材质证据：不调用 AI 生成、不出图，也不进入普通细节兜底。
            return blocks
        labels = [label for _content, label in blocks["details"]]
        # AI 微距主视觉：真实证据裁片作第一组参考图 + 标签作为材质焦点，
        # 让生成图严格复刻证据里的材质与工艺，不凭空编造表面纹理。
        material_refs = [png_data_url(content) for content, _label in blocks["details"]] + list(refs)
        focus = (
            f"Material focus: showcase the real {', '.join(labels)} material and workmanship "
            "visible in the first reference close-ups; keep the exact colour, texture and finish."
            if labels
            else "Material focus: showcase the real material and workmanship visible in the reference images."
        )
        macro_instructions = " ".join(
            part for part in (focus, str(instructions or "").strip()) if part
        )
        blocks["hero"] = render_hero_block(
            plan,
            copy=copy,
            refs=material_refs,
            render=render,
            category_id=category_id,
            category_seed=category_seed,
            subject=subject,
            instructions=macro_instructions,
            skeleton="",
            set_count=set_count,
            pose="",
            style_template=style_template,
            hero_override=hero_override,
            skip_hero=skip_hero,
            ai_notes=ai_notes,
        )
        # 材质证据与普通细节链路隔离：不识别 hero 部位/不切段兜底。
        return blocks
    blocks["hero"] = render_hero_block(
        plan,
        copy=copy,
        refs=refs,
        render=render,
        category_id=category_id,
        category_seed=category_seed,
        subject=subject,
        instructions=instructions,
        skeleton=skeleton,
        set_count=set_count,
        pose=pose,
        style_template=style_template,
        hero_override=hero_override,
        skip_hero=skip_hero,
        ai_notes=ai_notes,
    )
    if plan.details:
        confirmed_details: list[tuple[bytes, str]] = []
        if blocks.get("strict_details") and verified_detail_images and detail_images:
            for content, label in detail_images:
                key = " ".join(str(label or "").lower().split())
                if content and key and not any(
                    content == saved or key == " ".join(name.lower().split())
                    for saved, name in confirmed_details
                ):
                    confirmed_details.append((content, label))
            blocks["details"] = confirmed_details[:plan.details]
            if confirmed_details:
                blocks["detail_source"] = "generated"
                if plan.template == "infographic_hero":
                    blocks["generated_detail_count"] = len(blocks["details"])
                if len(confirmed_details) >= plan.details:
                    return blocks
        # 卖点场景图同样要保证最终 2-3 张细节卡：已验收的卖点卡不足时，沿用严格
        # 细节补图链路（真实部位裁片 + 同风格重绘/真实裁片兜底）补足张数。
        confirmed_detail_count = len(confirmed_details)
        if detail_images:
            # 只对套装件卡使用外部细节素材。单件 feature_cards 必须从最终 hero
            # 识别部位、精确裁切并共用坐标画引线，避免外部挑图与引线错配。
            if plan.template != "feature_cards" and not blocks.get("strict_details"):
                blocks["details"] = [
                    (content, label)
                    for content, label in list(detail_images)[: plan.details]
                    if content and str(label or "").strip()
                ]
                blocks["detail_source"] = "source"
                return blocks
        mode = str(detail_mode or "crop").strip().lower()
        specs: list[DetailSpec] = []
        if callable(specs_factory) and blocks["hero"]:
            try:
                specs = list(specs_factory(blocks["hero"]) or [])
            except Exception:  # noqa: BLE001 - 结构化失败不能阻断出图
                specs = []
        if plan.template == "feature_cards" or callable(detail_render):
            # AI 特写必须有对应局部；标注另须具备真实点位，不能靠切段猜坐标。
            specs = [spec for spec in specs if spec.crop and (spec.marker or plan.template != "feature_cards")]
        # 按部位在画面中的高度从上到下排序：细节清单、编号和右侧引线槽位
        # 全部用同一顺序，图上不会出现「1、5、2…」这种乱序编号。
        specs.sort(
            key=lambda spec: (
                spec.marker[1]
                if spec.marker
                else ((spec.crop[1] + spec.crop[3]) / 2 if spec.crop else 1.0)
            )
        )
        if confirmed_details:
            existing_labels = {" ".join(label.lower().split()) for _, label in confirmed_details}
            specs = [spec for spec in specs if " ".join(spec.display_label.lower().split()) not in existing_labels]
        parts = list(specs)
        from_specs = bool(specs)
        fallback_used = False
        labels = [
            str(item).strip()
            for item in (getattr(copy, "bullets", None) or [])
            if str(item or "").strip()
        ]
        if not from_specs and plan.template == "feature_cards":
            blocks["detail_source"] = "missing-callout-coords"
            if ai_notes is not None:
                ai_notes.append("marketing:callout:skipped:no-precise-coords")
            return blocks
        if not from_specs and callable(detail_render):
            if not confirmed_details:
                blocks["detail_source"] = "missing-detail-coords"
                return blocks
            if not selling_details:
                return blocks
        if not from_specs and callable(specs_factory):
            # 卖点场景图已验收卡片不足 2 张时，用真实商品区域裁切补足张数；
            # 其他非标注版式保留原有包围盒切段。
            specs = fallback_detail_specs(
                labels,
                limit=plan.details,
                bbox=_product_bbox_ratios(blocks["hero"]),
            )
            if confirmed_details:
                existing_labels = {" ".join(label.lower().split()) for _, label in confirmed_details}
                specs = [
                    spec for spec in specs
                    if " ".join(spec.display_label.lower().split()) not in existing_labels
                ]
            parts = list(specs)
            from_specs = bool(specs)
            fallback_used = from_specs
        if not from_specs:
            # 调用方没提供部位识别能力：仍然只生 hero，不按营销短词自由重画
            # （那种特写经常是歪的/不对位的，拼进去反而毁图）。
            blocks["detail_source"] = "label"
            return blocks
        blocks["callout_parts"] = []
        cropped_count = 0
        # 2026-12-05 回滚：细节微距不再追加品类材质长句——它把提示词顶长了一倍，
        # 实测稀释了「照着这张真实裁切画」的主约束。材质信息只由品类包在 hero
        # 提示词里体现一次。
        material_text = ""
        overflow_specs = [] if callable(detail_render) else fallback_detail_specs(
            labels, limit=plan.details, bbox=_product_bbox_ratios(blocks["hero"])
        )

        def _one_detail(pair: tuple[int, DetailSpec]) -> tuple[int, bytes, str, bool] | None:
            index, spec = pair
            cropped = crop_reference_bytes(blocks["hero"], spec.crop) if spec.crop else b""
            if callable(detail_render):
                if not cropped:
                    return None
                try:
                    content = detail_render(cropped, spec.display_label)
                except Exception:  # noqa: BLE001 - 单张特写失败只减卡
                    return None
                if not content:
                    return None
                return index, content, spec.display_label, False
            if mode == "crop" and cropped:
                if detail_crop_usable(cropped):
                    return index, lift_detail_exposure(cropped), spec.display_label, True
                if plan.template == "feature_cards":
                    return None
                alt = overflow_specs[index].crop if index < len(overflow_specs) else None
                alt_bytes = crop_reference_bytes(blocks["hero"], alt) if alt else b""
                if alt_bytes and detail_crop_usable(alt_bytes):
                    return index, lift_detail_exposure(alt_bytes), spec.display_label, True
                return None
            prompt = build_detail_prompt_from_spec(spec, material=material_text)
            block_refs = refs
            if cropped:
                block_refs = [png_data_url(cropped), *refs]
            try:
                content = render(prompt, block_refs, 1)
            except Exception:  # noqa: BLE001
                return None
            if not content:
                return None
            return index, lift_detail_exposure(content), spec.display_label, False

        target_specs = enumerate(specs)
        detail_results: list[tuple[int, bytes, str, bool]] = []
        needed = plan.details - len(confirmed_details)
        if specs:
            from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
            from itertools import islice  # noqa: PLC0415

            with ThreadPoolExecutor(
                max_workers=max(1, min(3, needed, len(specs))),
                thread_name_prefix="detail-block",
            ) as pool:
                # 只提交当前缺少的张数。信息图优先用剩余真实部位替换失败或重复的卡。
                seen_contents = {content for content, _ in confirmed_details}
                while needed and (batch := list(islice(target_specs, needed))):
                    futures = [pool.submit(copy_context().run, _one_detail, spec) for spec in batch]
                    for future in futures:
                        item = future.result()
                        if item and (not blocks.get("strict_details") or item[1] not in seen_contents):
                            detail_results.append(item)
                            seen_contents.add(item[1])
                            needed -= 1
                    if not blocks.get("strict_details"):
                        break
        detail_results.sort(key=lambda item: item[0])
        generated_detail_count = (
            confirmed_detail_count
            + sum(1 for _, _, _, cropped in detail_results if not cropped)
            if plan.template == "infographic_hero" and blocks.get("strict_details")
            else 0
        )
        if (mode == "generate" or blocks.get("strict_details")) and (
            not detail_results
            or (
                blocks.get("strict_details")
                and len(detail_results) + len(confirmed_details) < plan.details
            )
        ) and (blocks.get("strict_details") or not callable(detail_render)):
            # 严格信息图：生成卡仍是最低门槛；不足的槽位可用对应真实裁切补齐.
            # 普通版式只有全部生成失败才回退，避免弱化原有视觉质量。
            existing_indexes = {index for index, *_rest in detail_results}
            current_count = len(confirmed_details) + len(detail_results)
            for index, spec in enumerate(specs[: plan.details]):
                if current_count >= plan.details:
                    break
                if index in existing_indexes:
                    continue
                cropped = crop_reference_bytes(blocks["hero"], spec.crop) if spec.crop else b""
                if cropped and detail_crop_usable(cropped):
                    detail_results.append(
                        (index, lift_detail_exposure(cropped), spec.display_label, True)
                    )
                    current_count += 1
        blocks["details"] = list(confirmed_details)
        for _, content, label, _ in detail_results:
            if not blocks.get("strict_details") or not any(
                content == saved or " ".join(label.lower().split()) == " ".join(name.lower().split())
                for saved, name in blocks["details"]
            ):
                blocks["details"].append((content, label))
        if plan.template == "feature_cards":
            # Map each successful detail crop to its source record; marker and tile stay aligned.
            blocks["callout_parts"] = [
                {
                    "label": label,
                    "x": (specs[index].marker or (
                        (specs[index].crop[0] + specs[index].crop[2]) / 2,
                        (specs[index].crop[1] + specs[index].crop[3]) / 2,
                    ))[0] * 1000,
                    "y": (specs[index].marker or (
                        (specs[index].crop[0] + specs[index].crop[2]) / 2,
                        (specs[index].crop[1] + specs[index].crop[3]) / 2,
                    ))[1] * 1000,
                    "crop": list(specs[index].crop) if specs[index].crop else [],
                }
                for index, _content, label, _cropped in detail_results
                if index < len(specs) and specs[index].crop
            ]
        cropped_count = sum(1 for _, _, _, cropped_flag in detail_results if cropped_flag)
        crop_fallback_count = (
            cropped_count
            if blocks.get("strict_details") and generated_detail_count
            else 0
        )
        if blocks.get("strict_details"):
            blocks["generated_detail_count"] = generated_detail_count
        if callable(detail_render):
            if plan.template == "infographic_hero" and generated_detail_count and crop_fallback_count:
                blocks["detail_source"] = "generated+crop-fallback"
            elif plan.template == "infographic_hero" and blocks.get("strict_details") and not generated_detail_count:
                blocks["detail_source"] = "generated-missing"
            else:
                blocks["detail_source"] = "generated" if detail_results or confirmed_details else "generated-missing"
        elif mode == "generate":
            has_generated_detail = bool(blocks.get("strict_details") and generated_detail_count)
            has_generated_detail = has_generated_detail or bool(
                detail_results and cropped_count < len(detail_results)
            )
            if has_generated_detail and crop_fallback_count:
                blocks["detail_source"] = "generated+crop-fallback"
            elif has_generated_detail:
                blocks["detail_source"] = "generated"
            elif detail_results and blocks.get("strict_details"):
                blocks["detail_source"] = "generated-missing"
            elif detail_results:
                blocks["detail_source"] = "generated+fallback"
            else:
                blocks["detail_source"] = "spec"
        elif fallback_used and cropped_count:
            blocks["detail_source"] = "fallback-crop"
        else:
            blocks["detail_source"] = "crop" if cropped_count else "spec"
    return blocks


def compose(
    *,
    plan: BlockPlan,
    copy: MarketingCopy,
    blocks: dict[str, Any],
    callout_parts: list[dict] | None = None,
    engine_notes: list[str] | None = None,
    skeleton: str = "",
    contain: bool = False,
    style_template: str = "auto",
    visual_design: dict[str, Any] | None = None,
    background_bytes: bytes | None = None,
) -> bytes | None:
    """拼版：按模板 + 结构选排版函数；缺块时自动降级。

    ``skeleton`` 非空时走「多结构骨架」（S1-S4，HTML 优先）；
    浏览器不可用时统一回退到 PIL 的 S1 上下分栏。
    ``render_blocks`` 产出的 ``headline_hero`` 走独立影棚排版。
    ``contain=True``：成图终检发现商品被裁后重排，照片整图完整缩放不裁切。
    """
    visual_design = visual_design or blocks.get("visual_design")
    background_bytes = background_bytes or blocks.get("background_bytes")
    hero: bytes = blocks.get("hero") or b""
    details: list[tuple[bytes, str]] = list(blocks.get("details") or [])
    detail_source = str(blocks.get("detail_source") or "")
    category_id = str(blocks.get("category_id") or "")
    # 内容模块种子：同一商品稳定、不同商品不同——模板骨架不变，信息图内容
    # （规格标签/对比条/圆镜/场景条）按种子自动轮换。
    variant_seed = int(blocks.get("variant_seed") or 0)
    # 件数角标（如 3-PIECE SET）：全家福与套装清单右上角，缩略图下件数一眼可辨。
    set_count = int(blocks.get("set_count") or 0)
    badge = f"{set_count}-PIECE SET" if set_count > 1 else ""

    if plan.template == "headline_hero" and "variant_seed" in blocks:
        if not hero:
            return None
        return _compose_headline_studio(
            hero=hero, copy=copy, skeleton=skeleton, variant_seed=variant_seed,
            contain=contain, engine_notes=engine_notes,
        )
    contain = contain or (
        plan.template == "headline_hero" and str(skeleton).strip().upper() == "S4"
    )

    if plan.template == "material_macro":
        labels = [str(label or "").strip() for _content, label in details if str(label or "").strip()]
        if not details:
            if engine_notes is not None:
                engine_notes.append("material_macro:skipped:no-material-evidence")
            return None
        # 1) 有 AI 微距主视觉：走 HTML 海报（失败再走 PIL 海报）。
        if hero:
            try:
                from .html_composer import render_material_macro  # noqa: PLC0415

                rendered = render_material_macro(
                    hero=hero, copy=copy, labels=labels,
                    category_id=category_id, style_template=style_template,
                )
            except Exception:  # noqa: BLE001 - 浏览器不可用时回退 PIL 海报
                rendered = None
            if rendered:
                if engine_notes is not None:
                    engine_notes.append("material_macro:html")
                return rendered
            try:
                from .premium_composer import compose_material_macro_poster  # noqa: PLC0415

                rendered = compose_material_macro_poster(hero=hero, copy=copy, labels=labels)
            except Exception:  # noqa: BLE001 - 海报失败再退回真实证据拼版
                rendered = None
            if rendered:
                if engine_notes is not None:
                    engine_notes.append("material_macro:poster-pil")
                return rendered
        if not details:
            if engine_notes is not None:
                engine_notes.append("material_macro:skipped:compose-failed")
            return None
        # 2) AI 主图不可用时的兜底：仍用真实证据裁片排版，绝不编造材质。
        try:
            rendered = compose_material_macro(
                hero, details, copy, closeup=blocks.get("material_level") == "closeup",
            )
        except Exception:  # noqa: BLE001 - 材质证据不完整时跳过，不降级为普通海报
            rendered = None
        if rendered:
            if engine_notes is not None:
                engine_notes.append("material_macro:source-contain")
            return rendered
        if engine_notes is not None:
            engine_notes.append("material_macro:skipped:compose-failed")
        return None

    if plan.template in {"infographic_hero", "infographic_details"}:
        # 信息图独立于 S1-S4；严格链路至少保留一张真实 AI 细节，不补齐凑数。
        # 「使用场景图」（历史 key=infographic_details）走满幅场景 + 底部短词的
        # 独立版式（2026-12-02 从细节清单版式改版——与卖点场景同族且更弱）。
        return _compose_infographic(
            kind=plan.template,
            hero=hero,
            copy=copy,
            details=details,
            callout_parts=list(callout_parts or []),
            category_id=category_id,
            engine_notes=engine_notes,
            style_template=style_template,
            variant_seed=variant_seed,
            strict_details=bool(blocks.get("strict_details", True)),
            required_details=plan.details,
            detail_source=detail_source,
            generated_detail_count=int(
                blocks["generated_detail_count"]
                if "generated_detail_count" in blocks
                else len(details)
            ),
            contain=contain,
            visual_design=visual_design,
        )

    if plan.template == "set_scene" and hero:
        # 场景实拍：全幅 lifestyle 图（信息克制），浏览器不可用回退 S3 满版海报。
        from .premium_composer import filter_copy  # noqa: PLC0415

        safe = MarketingCopy(
            headline=filter_copy(copy.headline),
            subline=filter_copy(copy.subline),
            bullets=[filter_copy(item) for item in (copy.bullets or [])],
        )
        try:
            from .infographic_composer import render_set_scene  # noqa: PLC0415

            rendered = render_set_scene(
                hero=hero,
                copy=safe,
                category_id=category_id,
                style_template=style_template,
            )
        except Exception:  # noqa: BLE001 - 排版引擎问题不能阻断出图
            rendered = b""
        if rendered:
            if engine_notes is not None:
                engine_notes.append("set_scene:html")
            return rendered

    if plan.template == "set_family" and hero:
        # 全家福海报：新 HTML 组件（米白/衬线斜体/品类强调色，信息克制）优先；
        # 浏览器不可用回退 S3 骨架海报（继续往下走骨架分支）。
        from .premium_composer import filter_copy  # noqa: PLC0415

        safe = MarketingCopy(
            headline=filter_copy(copy.headline),
            subline=filter_copy(copy.subline),
            bullets=[filter_copy(item) for item in (copy.bullets or [])],
        )
        try:
            from .infographic_composer import render_set_family  # noqa: PLC0415

            rendered = render_set_family(
                hero=hero,
                copy=safe,
                category_id=category_id,
                style_template=style_template,
                badge=badge,
            )
        except Exception:  # noqa: BLE001 - 排版引擎问题不能阻断出图
            rendered = b""
        if rendered:
            if engine_notes is not None:
                engine_notes.append("set_family:html")
            return rendered

    if plan.template == "set_lineup":
        # 套装清单 = A+ 风格「件清单 + 全家福编号引线」；件坐标来自本地合成
        # 的抠图变换映射，引线绝对准。渲染复用信息图细节标注的版式引擎。
        # 件标签能从文案短词匹配到更长卖点就升级（只匹配不编造）。
        if not hero:
            return None
        bullets = list(getattr(copy, "bullets", None) or [])
        lineup_details = [
            (content, enrich_piece_label(label, bullets)) for content, label in details
        ]
        lineup_parts = [
            {**part, "label": enrich_piece_label(str(part.get("label") or ""), bullets)}
            for part in (callout_parts or [])
        ]
        return _compose_infographic(
            kind="set_lineup",
            hero=hero,
            copy=copy,
            details=lineup_details,
            callout_parts=lineup_parts,
            category_id=category_id,
            engine_notes=engine_notes,
            style_template=style_template,
            badge=badge,
            visual_design=visual_design,
        )

    if plan.template == "set_cards":
        if not details:
            return None
        try:
            rendered = compose_set_cards(details, copy)
        except Exception:  # noqa: BLE001 - 排版问题不能阻断整批出图
            return None
        if engine_notes is not None:
            engine_notes.append("set_cards:pil")
        return rendered

    if plan.template == "set_value":
        if not hero or not details:
            return None
        from .premium_composer import filter_copy  # noqa: PLC0415

        safe = MarketingCopy(
            headline=filter_copy(copy.headline),
            subline=filter_copy(copy.subline),
            bullets=[filter_copy(item) for item in (copy.bullets or [])],
        )
        try:
            from .infographic_composer import render_set_value  # noqa: PLC0415

            rendered = render_set_value(
                hero=hero,
                details=details,
                copy=safe,
                category_id=category_id,
                set_count=set_count,
                style_template=style_template,
            )
        except Exception:  # noqa: BLE001 - 排版引擎问题不能阻断出图
            rendered = b""
        if rendered:
            if engine_notes is not None:
                engine_notes.append("set_value:html")
            return rendered
        try:
            rendered = compose_set_value(hero, details, copy, set_count)
        except Exception:  # noqa: BLE001 - 排版问题不能阻断整批出图
            return None
        if engine_notes is not None:
            engine_notes.append("set_value:pil")
        return rendered

    if plan.template == "set_flow":
        if not details:
            return None
        try:
            rendered = compose_set_flow(details, copy)
        except Exception:  # noqa: BLE001 - 排版问题不能阻断整批出图
            return None
        if engine_notes is not None:
            engine_notes.append("set_flow:pil")
        return rendered

    if plan.template == "feature_cards" and not details:
        if engine_notes is not None:
            engine_notes.append("feature_cards:skipped:no-callout-details")
        return None

    if plan.template == "feature_cards" and hero and details:
        # 细节标注的编号引线是版式本体：即使本次分到了 S1-S4 骨架，也优先用
        # 专用 callout 版式（骨架版不会画标注点，用户看到的就是「没有标注」）。
        callouts = list(blocks.get("callout_parts") or [])
        try:
            valid_callouts = len(callouts) == len(details) and all(
                0 <= float(part[axis]) <= 1000
                for part in callouts for axis in ("x", "y")
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            valid_callouts = False
        if not valid_callouts:
            if engine_notes is not None:
                engine_notes.append("feature_cards:skipped:callout-detail-mismatch")
            return None
        rendered = _compose_feature_cards_html(
            hero,
            details,
            copy,
            category_id,
            callouts,
            **({"visual_design": visual_design} if visual_design else {}),
            **({"background_bytes": background_bytes} if background_bytes else {}),
        )
        if rendered:
            if engine_notes is not None:
                engine_notes.append("feature_cards:callout-html")
            return rendered
        if engine_notes is not None:
            engine_notes.append("feature_cards:callout-pil")
        return compose_feature_cards(
            hero,
            details,
            copy,
            callouts,
        )

    if plan.details and detail_source == "label" and not skeleton:
        # 视觉模型没标出部位坐标、也没有骨架可补内容时，细节块是模型按短词自由
        # 重画的（缺块图常见「歪的/不对位」的特写）。与其把废图拼进成品，不如
        # 这张版式直接不出。有骨架时改由骨架用短词/图标卡补齐，不会再出废特写。
        if engine_notes is not None:
            engine_notes.append(f"{plan.template}:skipped:no-part-coords")
        return None

    if skeleton and plan.template not in {"white_main", "material_macro"} and hero:
        # 细节卡缺位时不再整张不出：骨架会用短词/图标卡补齐内容，
        # 用户看到的是一张完整的图，而不是被砍掉的版式。
        rendered = _compose_skeleton_html(
            template=plan.template,
            skeleton=skeleton,
            hero=hero,
            copy=copy,
            details=details,
            callout_parts=list(callout_parts or []),
            category_id=category_id,
            contain=contain,
            style_template=style_template,
            badge=badge if plan.template == "set_family" else "",
            visual_design=visual_design,
        )
        if rendered:
            if engine_notes is not None:
                engine_notes.append(f"{plan.template}:{skeleton}:html")
            return rendered
        if engine_notes is not None:
            engine_notes.append(f"{plan.template}:{skeleton}:pil-fallback")
        return compose_band_skeleton(
            hero,
            plan.template,
            copy,
            details,
            list(callout_parts or []),
            contain=contain,
        )

    if plan.template == "feature_strip":
        if not hero or not details:
            return None
        return compose_feature_strip(hero, details, copy)
    if plan.template == "white_main":
        # 纯白底主图：优先本地抠图（u2netp，随包分发）→ 商品边缘独立、白底必然 255；
        # 模型缺失时退回「近白背景归一化」；两者都不成立就不出图，宁缺毋滥。
        if not hero:
            return None
        cleaned = None
        source = ""
        try:
            from .dimension_source_reuse import clean_product_canvas  # noqa: PLC0415

            cleaned = clean_product_canvas(hero, side=CANVAS_SIZE, model_name="u2netp")
            if cleaned:
                source = "cutout"
        except Exception:  # noqa: BLE001 - 抠图失败不能阻断出图
            cleaned = None
        if not cleaned:
            try:
                from .white_main import white_background_main  # noqa: PLC0415

                cleaned = white_background_main(hero, side=CANVAS_SIZE)
                if cleaned:
                    source = "normalized"
            except Exception:  # noqa: BLE001
                cleaned = None
        if not cleaned:
            if engine_notes is not None:
                engine_notes.append("white_main:no-white-background")
            return None
        if engine_notes is not None:
            engine_notes.append(f"white_main:{source}")
        return cleaned
    if not hero:
        return None
    rendered = _compose_marketing_html(hero, plan.template, copy, category_id)
    if rendered:
        if engine_notes is not None:
            engine_notes.append(f"{plan.template}:html")
        return rendered
    if engine_notes is not None:
        engine_notes.append(f"{plan.template}:pil")
    return compose_marketing_image(hero, plan.template, copy)


def _compose_headline_studio(
    *, hero: bytes, copy: MarketingCopy, skeleton: str, variant_seed: int,
    contain: bool, engine_notes: list[str] | None,
) -> bytes:
    from .layout_variants import studio_backdrop, studio_layout  # noqa: PLC0415
    from .premium_composer import filter_copy  # noqa: PLC0415

    safe = MarketingCopy(headline=filter_copy(copy.headline), subline=filter_copy(copy.subline))
    backdrop = studio_backdrop(variant_seed)
    layout = studio_layout(skeleton)
    if not contain:
        try:
            from .html_composer import render_studio, studio_product_cutout  # noqa: PLC0415

            foreground = studio_product_cutout(hero)
            rendered = render_studio(
                hero=foreground, headline=safe.headline, subline=safe.subline,
                layout=layout, backdrop=backdrop,
            ) if foreground else b""
        except Exception:  # noqa: BLE001 - 浏览器不可用时回退本地位图排版
            rendered = b""
        if rendered:
            if engine_notes is not None:
                engine_notes.append(f"headline_hero:studio:{layout}:{backdrop}:html")
            return rendered
    # 裁切类 QC 重排走独立渲染路径，便于复检；照片完整缩放到信息带上方。
    rendered = _compose_studio_pil(hero, safe)
    if engine_notes is not None:
        mode = "pil-contain" if contain else "pil-fallback"
        engine_notes.append(f"headline_hero:studio:{mode}")
    return rendered


def _compose_studio_pil(hero: bytes, copy: MarketingCopy) -> bytes:
    from io import BytesIO

    from PIL import Image, ImageDraw, ImageOps

    from .premium_composer import _draw_band_headline, _fit_label_to_cell  # noqa: PLC0415

    side = CANVAS_SIZE
    margin = round(side * .055)
    photo_height = round(side * .69)
    page = Image.new("RGB", (side, side), "#faf7f1")
    with Image.open(BytesIO(hero)) as source:
        source = ImageOps.exif_transpose(source).convert("RGBA")
        photo = ImageOps.contain(source, (side, photo_height), Image.Resampling.LANCZOS)
    # 用照片边缘像素向外延展，整栏照片没有内嵌矩形边框，也不对主体做遮罩。
    left = (side - photo.width) // 2
    right = left + photo.width
    top = (photo_height - photo.height) // 2
    bottom = top + photo.height
    panel = Image.new("RGBA", (side, photo_height), "#faf7f1")
    panel.paste(photo, (left, top))
    for x, fill_x, width in ((0, 0, left), (photo.width - 1, right, side - right)):
        if width:
            edge = photo.crop((x, 0, x + 1, photo.height))
            panel.paste(edge.resize((width, photo.height)), (fill_x, top))
    for y, fill_y, height in ((top, 0, top), (bottom - 1, bottom, photo_height - bottom)):
        if height:
            edge = panel.crop((0, y, side, y + 1))
            panel.paste(edge.resize((side, height)), (0, fill_y))
    page.paste(panel, (0, 0), panel)
    draw = ImageDraw.Draw(page)
    bottom = _draw_band_headline(
        draw, copy, canvas=side, top=margin + photo_height + round(side * .035),
        base_ratio=.042, left=margin, max_width=side - margin * 2,
    )
    if copy.subline:
        text, font = _fit_label_to_cell(
            draw, copy.subline, base_size=round(side * .022),
            max_width=side - margin * 2, min_size=round(side * .014),
        )
        draw.text((margin, bottom + round(side * .012)), text, font=font, fill="#534d46")
    result = BytesIO()
    page.save(result, format="JPEG", quality=92)
    return result.getvalue()


def _compose_marketing_html(
    hero: bytes, template: str, copy: MarketingCopy, category_id: str = ""
) -> bytes:
    """HTML/CSS 版「照片+文案」版式；任何失败返回空 bytes 让调用方回退 PIL。"""
    try:
        from .html_composer import LAYOUT_TEMPLATES, render_marketing  # noqa: PLC0415
        from .premium_composer import filter_copy  # noqa: PLC0415

        if template not in LAYOUT_TEMPLATES:
            return b""
        return render_marketing(
            template=template,
            hero=hero,
            headline=filter_copy(copy.headline),
            subline=filter_copy(copy.subline),
            bullets=[filter_copy(item) for item in (copy.bullets or [])],
            benefits=[
                (filter_copy(title), filter_copy(detail))
                for title, detail in (getattr(copy, "benefits", None) or [])
            ],
            category_id=category_id,
        )
    except Exception:  # noqa: BLE001 - 排版引擎问题绝不能阻断出图
        return b""


def _compose_infographic(
    *,
    kind: str,
    hero: bytes,
    copy: MarketingCopy,
    details: list[tuple[bytes, str]],
    callout_parts: list[dict],
    category_id: str = "",
    engine_notes: list[str] | None = None,
    style_template: str = "auto",
    badge: str = "",
    variant_seed: int = 0,
    strict_details: bool = True,
    required_details: int = 3,
    detail_source: str = "",
    generated_detail_count: int = 0,
    contain: bool = False,
    visual_design: dict[str, Any] | None = None,
) -> bytes:
    """Strict hero infographics require at least one reliable generated detail."""

    strict_hero = kind == "infographic_hero" and strict_details
    if strict_hero and (
        required_details <= 0
        or not 1 <= len(details) <= required_details
        or any(not content or not str(label or "").strip() for content, label in details)
        or generated_detail_count < 1
    ):
        if engine_notes is not None:
            engine_notes.append(
                f"{kind}:skipped:incomplete-generated-details:"
                f"{len(details)}/{required_details}:generated{generated_detail_count}"
            )
        return b""
    if not hero:
        return b""
    from .premium_composer import filter_copy  # noqa: PLC0415

    cleaned = MarketingCopy(
        headline=filter_copy(copy.headline),
        subline=filter_copy(copy.subline),
        bullets=[filter_copy(item) for item in (copy.bullets or [])],
        benefits=[(filter_copy(title), filter_copy(description)) for title, description in (copy.benefits or [])],
    )
    rendered = b""
    try:
        from .infographic_composer import render_infographic  # noqa: PLC0415

        rendered = render_infographic(
            kind,
            hero=hero,
            copy=cleaned,
            details=details,
            callout_parts=callout_parts,
            category_id=category_id,
            style_template=style_template,
            badge=badge,
            variant_seed=variant_seed,
            contain=contain,
            visual_design=visual_design,
        )
    except Exception:  # noqa: BLE001 - 排版引擎问题不能阻断整批出图
        rendered = b""
    if rendered:
        if engine_notes is not None:
            engine_notes.append(f"{kind}:html")
        return rendered
    if strict_hero:
        # 普通 PIL 海报不会保留信息图底部细节及原构图，不能冒充成功。
        if engine_notes is not None:
            engine_notes.append(f"{kind}:skipped:layout-render-failed")
        return b""
    # 浏览器挂了不再整张不出：按信息量降级 PIL 版式（引线标注 > 真实细节卡 >
    # 纯标题），一张降级图远比轮播里缺一张有用。
    try:
        if kind == "infographic_details":
            fallback = compose_marketing_image(hero, "use_cases", cleaned)
        elif details and callout_parts:
            pair_count = min(2, len(details), len(callout_parts))
            fallback = compose_feature_cards(
                hero, details[:pair_count], cleaned, list(callout_parts[:pair_count]),
            )
        else:
            fallback = compose_marketing_image(hero, "headline_hero", cleaned)
    except Exception:  # noqa: BLE001
        fallback = b""
    if fallback and engine_notes is not None:
        engine_notes.append(f"{kind}:pil-fallback")
    return fallback


def _compose_skeleton_html(
    *,
    template: str,
    skeleton: str,
    hero: bytes,
    copy: MarketingCopy,
    details: list[tuple[bytes, str]],
    callout_parts: list[dict],
    category_id: str = "",
    contain: bool = False,
    style_template: str = "auto",
    badge: str = "",
    visual_design: dict[str, Any] | None = None,
) -> bytes:
    """HTML/CSS 版多结构骨架；任何失败返回空 bytes 让调用方回退 PIL。"""
    try:
        from .html_composer import render_skeleton  # noqa: PLC0415
        from .premium_composer import filter_copy  # noqa: PLC0415

        return render_skeleton(
            template=template,
            skeleton=skeleton,
            hero=hero,
            headline=filter_copy(copy.headline),
            subline=filter_copy(copy.subline),
            bullets=[filter_copy(item) for item in (copy.bullets or [])],
            benefits=[
                (filter_copy(title), filter_copy(detail))
                for title, detail in (getattr(copy, "benefits", None) or [])
            ],
            details=details,
            callout_parts=callout_parts,
            category_id=category_id,
            contain=contain,
            style_template=style_template,
            badge=badge,
        )
    except Exception:  # noqa: BLE001 - 排版引擎问题绝不能阻断出图
        return b""


def _compose_feature_cards_html(
    hero: bytes,
    details: list[tuple[bytes, str]],
    copy: MarketingCopy,
    category_id: str = "",
    callout_parts: list[dict] | None = None,
    visual_design: dict[str, Any] | None = None,
    background_bytes: bytes | None = None,
) -> bytes:
    """HTML/CSS 版合并细节标注；浏览器失败回退 PIL。"""
    try:
        from .html_composer import render_feature_cards  # noqa: PLC0415

        return render_feature_cards(
            hero=hero,
            cards=details,
            callout_parts=callout_parts or [],
            headline=str(copy.headline or ""),
            subline=str(copy.subline or ""),
            category_id=category_id,
            visual_design=visual_design,
            background_bytes=background_bytes,
        )
    except Exception:  # noqa: BLE001 - 排版引擎问题绝不能阻断出图
        return b""
