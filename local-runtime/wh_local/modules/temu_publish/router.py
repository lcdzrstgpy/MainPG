"""Temu 商品发布配套 API（/api/temu-publish）。"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from ...session import Actor, actor_from_authorization
from .client import TemuCredentialMissing, TemuGatewayError, clear_shared_catalog_cache
from . import submissions as submission_ledger
from .submissions import DuplicateSubmission
from .gateway_sync import mark_provider_credentials_stale, sync_provider_credentials
from .library import (
    collect_all_draft_entries,
    materialize_draft_search,
    paginate_draft_library,
    scan_draft_library,
)
from .schemas import (
    DetailImageUploadRequest,
    DimensionCheckRequest,
    CategoryMatchRequest,
    GoodsDraftInput,
    ImageUploadRequest,
    ImageUploadUrlRequest,
    SizeChartCreateRequest,
    SpecCreateRequest,
    TemuSettingsUpdate,
    TemuShopCreate,
)
from .service import TemuPublishService

logger = logging.getLogger("wh_local.temu_publish")

# 网关鉴权类错误：告诉用户到底该改哪一处，而不是只丢一句「client_id or token is invalid」。
# 网关错误 → (一句话结论, 怎么改, 该去哪个区块改)
#
# 结论和原话要分开：Temu 的原话是直译（「体积内容必须遵循最长边 ≥ 次长边 ≥ 最短边原则」），
# 用户看不懂「体积内容」指的是长宽高；但原话不能丢，排障时只有它能对上 Temu 的文档。
# 第三项是发布页的区块 id，前端据此在报错条上给一个「去改」按钮。
_GATEWAY_HINTS: dict[str, tuple[str, str, str]] = {
    "CLIENT_TOKEN_REQUIRED": (
        "服务商凭据没填全",
        "这里要填服务商后台的 client_id / token，不是 Temu 店铺的 access_token",
        "",
    ),
    "CLIENT_TOKEN_INVALID": (
        "服务商网关不认这组凭据（跟店铺 access_token 无关，请求还没到 Temu）",
        "让给凭据的人确认：client 和 token 是不是同一对、有没有被重置、本机公网 IP 在不在白名单",
        "",
    ),
    "CLIENT_PERMISSION_DENIED": (
        "服务商网关拒绝了这个 client",
        "多半是应用没开该接口权限，或本机 IP 不在白名单",
        "",
    ),
    "7000006": (
        "这个 access_token 没和商务应用绑定",
        "回店铺后台重新授权，再把新 token 填进来",
        "",
    ),
    # Temu 校验「属性 + 规格」两套定义，任一对不上都回这个码。
    # 2026-11-03 实测：桌布 / 化妆包这类 **没有销售属性** 的类目，真正原因是补的规格
    # 不是该类目的合法值（id 全 0 的占位、或值不在「颜色」预设值里），跟缓存新旧无关。
    # 所以文案别再一口咬定「属性表过时」，先让用户看 Temu 给没给具体字段。
    "6000002": (
        "类目属性/规格跟 Temu 对不上",
        "原话里点名了具体属性（如「属性[颜色]校验错误」）就改那一项；没点名就把必填属性、"
        "规格重新选一遍再提交（没有销售属性的类目会自动补一条真实规格占位，不用自己造）",
        "sec-info",
    ),
    "NETWORK_ERROR": (
        "连不上服务商网关",
        "常见原因是系统代理把这条国内网关请求也劫走了；确实需要走代理时用环境变量 WH_TEMU_PROXY 指定",
        "",
    ),
}

# 没见过的错误码用 Temu 原话兜底。这些说法全部来自真实失败记录（temu_publish_submissions），
# 出现新说法就往这里加一行 —— 比死等错误码表补全快得多。
# 顺序有意义：更具体的放前面（「轮播图最少 3 张」要先于泛化的「图片」）。
_GATEWAY_PATTERNS: list[tuple[str, tuple[str, str, str]]] = [
    ("体积内容|最长边|次长边|最短边", (
        "长宽高不合规",
        "按实际尺寸填长宽高（单位厘米，不能是 0）；提交时会自动按长→短排序，仍然报这个多半是数值超范围或填反了",
        "sec-pack",
    )),
    ("发货时效|shipment", (
        "这个发货时效档位 Temu 不收",
        "换 1 / 2 / 7 个工作日再提交，自定义档位不一定被接受",
        "sec-pack",
    )),
    ("轮播图最少|轮播图不足|at least 3", (
        "轮播图不够",
        "补到 3 张以上（最多 10 张），第一张是主图",
        "sec-info",
    )),
    ("素材图|Material Image", (
        "产品素材图不合规",
        "要 1:1、宽 ≥800 的方图；服饰类目不能拿 3:4 的轮播图顶",
        "sec-info",
    )),
    ("详情图|Detail graphic", (
        "详情图不合规",
        "详情图会被统一缩到 800 宽；仍报错就把这个模块删掉重传",
        "sec-info",
    )),
    ("属性|propertyId|property", (
        "类目属性跟 Temu 对不上",
        "按原话点名的属性改；没点名就把必填属性重新选一遍再提交",
        "sec-info",
    )),
    ("规格|spec|SKC", (
        "规格/变种不合规",
        "颜色、尺码必须用类目预设值，自己造的值会被拒",
        "sec-variant",
    )),
    ("申报价|价格|price", (
        "申报价不合规",
        "必须是大于 0 的数字，币种固定 CNY",
        "sec-variant",
    )),
    ("库存|stock", (
        "库存不合规",
        "不能是负数；0 是允许的（先建品后补货）",
        "sec-variant",
    )),
    ("类目|category", (
        "类目链有问题",
        "确认选到了叶子类目，并且这个类目在店铺后台能建品",
        "sec-base",
    )),
]

_CATEGORY_ATTRS_CHANGED = "6000002"


def _gateway_message(error_code: str, message: str) -> tuple[str, str]:
    """网关错误 →（给用户看的整句, 该去哪个区块改）。

    整句的结构：「Temu 拒绝了这次提交：<结论>（原话：…，错误码 X）。<怎么改>」。
    认不出来的错误码/说法，就把原话原样给出去 + 提醒转给对接人 ——
    比只剩一句英文直译强，也不会假装我们知道怎么修。
    """
    reason = (message or "").strip() or "未返回原因"
    code = str(error_code or "").strip()
    title = hint = section = ""
    known = _GATEWAY_HINTS.get(code.upper())
    if known:
        title, hint, section = known
    else:
        for pattern, info in _GATEWAY_PATTERNS:
            if re.search(pattern, reason, re.I):
                title, hint, section = info
                break
    if not title:
        suffix = f"（错误码 {code}）" if code else ""
        return (
            f"Temu 拒绝了这次提交：{reason}{suffix}。这条原因还没归过类，把上面原话发给对接人看",
            "",
        )
    tail = f"（原话：{reason}，错误码 {code}）" if code else f"（原话：{reason}）"
    text = f"Temu 拒绝了这次提交：{title}{tail}"
    return (f"{text}。{hint}" if hint else text), section


# 需要到服务商/上游修配置的错误码，按网关错误（502）返回，便于前端区分“参数问题”。
_UPSTREAM_ERROR_CODES = {
    "CLIENT_TOKEN_REQUIRED",
    "CLIENT_TOKEN_INVALID",
    "CLIENT_PERMISSION_DENIED",
    "7000006",  # access_token and app_key are not mapping
    "UPSTREAM_ERROR",
    "NETWORK_ERROR",
    "INVALID_RESPONSE",
}

# 「服务商凭据本身不对」的错误码子集：命中后自动去服务器拉最新的那一对。
# CLIENT_TOKEN_REQUIRED / INVALID 是客户端凭据缺/错；PERMISSION_DENIED 是
# 服务商把这对凭据停了（重置 token 后旧值就会变成这个），都必须触发换新。
_PROVIDER_CREDENTIAL_ERRORS = frozenset(
    {"CLIENT_TOKEN_REQUIRED", "CLIENT_TOKEN_INVALID", "CLIENT_PERMISSION_DENIED"}
)


# 草稿库聚合结果短缓存：进页面/切页签回来不必重新扫 8 个任务 + 6 个批次。
# key = (账号, limit)；「刷新」按钮会带 refresh=1 绕过。
#
# TTL 从 60 秒放到 180 秒：聚合本身要跑 8 次 task_preview（实测约 1 秒），
# 60 秒意味着用户来回切几次页签就重扫一遍，体感就是「每次都慢」。
# 加长不会让用户看到过期数据 —— 「发布成功的商品从库里消失」这一步不走缓存
# （见 draft_library 里的 published_draft_ids，每次实时过滤）。
_LIBRARY_CACHE: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}
_LIBRARY_CACHE_TTL = 180.0
_LIBRARY_CACHE_LOCK = threading.Lock()

# 搜索结果缓存：key = (账号, 归一化关键字)，存的是「扫完全库的命中集合」（不带图片），
# 翻页/切来源都在它上面切，不用每页重扫。图片投影仍然按页做，所以缓存里没法存整页。
_SEARCH_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_SEARCH_CACHE_TTL = 120.0
_SEARCH_CACHE_MAX = 64


def _evict_search_cache(now: float) -> None:
    """缓存满了先删过期的，再按时间淘汰最老的。

    一条命中集合可能带几百上千个条目（每个还带着变种列表），随手打几个关键字
    就能塞满；只删「过期」不够 —— 用户连打十几个字时全是新鲜的，内存会一直涨。
    """
    if len(_SEARCH_CACHE) < _SEARCH_CACHE_MAX:
        return
    cutoff = now - _SEARCH_CACHE_TTL
    for stale_key in [key for key, value in _SEARCH_CACHE.items() if value[0] < cutoff]:
        _SEARCH_CACHE.pop(stale_key, None)
    if len(_SEARCH_CACHE) < _SEARCH_CACHE_MAX:
        return
    overflow = len(_SEARCH_CACHE) - _SEARCH_CACHE_MAX + 1
    for oldest_key, _value in sorted(_SEARCH_CACHE.items(), key=lambda item: item[1][0])[:overflow]:
        _SEARCH_CACHE.pop(oldest_key, None)


def create_temu_publish_router(
    database_path: Path,
    *,
    product_processing: Any | None = None,
    pod_service_getter: Any | None = None,
    remote_token_resolver: Any | None = None,
    customer_auth_base_url: str = "",
) -> APIRouter:
    router = APIRouter(prefix="/api/temu-publish", tags=["temu-publish"])
    service = TemuPublishService(database_path)

    def _sync_gateway(actor: Actor, *, force: bool = False) -> bool:
        """本地没有服务商凭据时，从客户中心拉一次（静默失败，退回随包兜底）。

        服务商 YL client/token 是整个系统共用的一对，不该让用户手填；
        装好的包登录一次就自动配好，换机器也不用重来。

        ``force=True``：网关刚说凭据失效，跳过 5 分钟核对节流立刻重拉 ——
        服务商重置 token 后，老用户重试一次就能自动换成新值。
        """
        if not customer_auth_base_url or remote_token_resolver is None:
            return False
        return sync_provider_credentials(
            database_path,
            actor.id,
            base_url=customer_auth_base_url,
            token_resolver=lambda: remote_token_resolver(actor),
            force=force,
        )

    def _is_provider_credential_error(exc: Exception) -> bool:
        """网关因为「client/token 不对」拒绝时返回 True（和参数错区分开）。"""
        return isinstance(exc, TemuGatewayError) and str(exc.error_code or "").upper() in (
            _PROVIDER_CREDENTIAL_ERRORS
        )

    def _service(actor: Actor) -> TemuPublishService:
        """凭证按账号隔离：每次请求都换成当前登录账号的店铺上下文。"""
        return service.with_owner(actor.id)

    def _search_library(
        actor: Actor,
        needle: str,
        *,
        source: str,
        page: int,
        page_size: int,
        refresh: bool,
    ) -> dict[str, Any]:
        """全量搜索：扫全库 → 缓存命中集合 → 按页补图片。

        缓存只存「扫完后命中的条目（AI 侧没图）」，因为图片投影是按页做的；
        翻页、切来源筛选都在这份命中集合上切，不会重扫任务。
        """
        key = (actor.id, needle.lower())
        now = time.time()
        scan: dict[str, Any] | None = None
        if not refresh:
            with _LIBRARY_CACHE_LOCK:
                hit = _SEARCH_CACHE.get(key)
            if hit and now - hit[0] < _SEARCH_CACHE_TTL:
                scan = hit[1]
        if scan is None:
            pod_service = pod_service_getter() if callable(pod_service_getter) else None
            scan = scan_draft_library(
                product_processing=product_processing,
                pod_service=pod_service,
                actor=actor,
                query=needle,
            )
            with _LIBRARY_CACHE_LOCK:
                _evict_search_cache(now)
                _SEARCH_CACHE[key] = (now, scan)

        # 已发布过的商品照旧实时剔除（不走缓存，发布完刷新立刻消失）
        published = submission_ledger.published_draft_ids(database_path, actor.id)
        # 直链条目 id 是 direct:{draft_id}，排除集合里补上映射后的 id
        exclude_ids = set(published) | {f"direct:{item}" for item in published}
        return materialize_draft_search(
            scan,
            product_processing=product_processing,
            actor=actor,
            source=source,
            page=page,
            page_size=page_size,
            exclude_ids=exclude_ids,
        )

    def _handle(exc: Exception) -> HTTPException:
        if isinstance(exc, DuplicateSubmission):
            # 409：前端靠 detail.message 里的「重复提交」前缀弹二次确认
            return HTTPException(
                status_code=409,
                detail={
                    "error_code": "TEMU_DUPLICATE_SUBMISSION",
                    "message": str(exc),
                    "previous_status": exc.previous_status,
                    "previous_at": exc.previous_at,
                },
            )
        if isinstance(exc, TemuCredentialMissing):
            return HTTPException(
                status_code=503,
                detail={"error_code": "TEMU_CREDENTIAL_MISSING", "message": str(exc)},
            )
        if isinstance(exc, ValueError):
            return HTTPException(
                status_code=422,
                detail={"error_code": "INVALID_ARGUMENT", "message": str(exc)},
            )
        if isinstance(exc, TemuGatewayError):
            if exc.http_status == 429:
                status = 429
            elif exc.http_status in (401, 403) or exc.error_code in _UPSTREAM_ERROR_CODES:
                status = 502
            else:
                status = 400
            # 6000002 = Temu 说「货品类目属性更新」。本地类目/属性表缓存有 1 小时 TTL，
            # 这段时间里组出来的 pid/vid 全是旧的，提交必被拒 —— 而且用户刷新页面也还是
            # 命中同一份缓存，会一直卡在同一个错上。这里直接清掉，让下一次请求拿到新表。
            gateway_message, gateway_section = _gateway_message(exc.error_code, exc.message)
            if str(exc.error_code or "") == _CATEGORY_ATTRS_CHANGED:
                # ⚠️ 不能用 service.client()：_handle 是模块级闭包，拿不到当前 actor，
                # 那会构造出一个「按默认凭证」的实例，清的是它自己的空缓存 ——
                # 真正在用的那份纹丝不动，于是「点了刷新、错误照旧」。
                # 类目/属性缓存已经放到模块级共享，这里直接清那份。
                try:
                    dropped = clear_shared_catalog_cache()
                    logger.warning("类目属性已更新，清掉共享类目/属性缓存 %s 条", dropped)
                except Exception:  # noqa: BLE001 - 清缓存失败不能盖掉原始错误
                    logger.warning("清类目缓存失败", exc_info=True)
            # 把上游原话打进日志：access log 只有状态码，出问题时无从下手
            logger.warning(
                "Temu 拒绝请求 api_type=%s error_code=%s http=%s message=%s",
                exc.api_type,
                exc.error_code,
                exc.http_status,
                exc.message,
            )
            # 前端只对「看起来像英文」的未知错误兜底成「操作失败」，所以这里包成中文，
            # 让 Temu 的原话能直接显示给用户（否则永远只有一个状态码可看）。
            return HTTPException(
                status_code=status,
                detail={
                    "error_code": exc.error_code or "TEMU_GATEWAY_ERROR",
                    "message": gateway_message,
                    "section": gateway_section,
                    "api_type": exc.api_type,
                },
            )
        logger.exception("temu_publish 未预期异常")
        return HTTPException(status_code=500, detail={"error_code": "INTERNAL", "message": str(exc)})

    # ---------- 凭证 ----------

    @router.get("/settings")
    def get_settings(actor: Actor = Depends(actor_from_authorization)) -> dict[str, Any]:
        """只返回当前账号的配置状态与脱敏提示，不返回密钥原文。"""
        _sync_gateway(actor)
        return _service(actor).settings_status()

    @router.put("/settings")
    def save_settings(
        payload: TemuSettingsUpdate,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).save_settings(payload, actor.id)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.delete("/settings")
    def clear_settings(actor: Actor = Depends(actor_from_authorization)) -> dict[str, Any]:
        """解绑：删掉当前账号名下保存的店铺凭证（不影响其他账号）。"""
        return _service(actor).clear_settings(actor.id)

    @router.get("/settings/shops")
    def list_shops(actor: Actor = Depends(actor_from_authorization)) -> dict[str, Any]:
        """已保存的店铺列表（含当前启用标记）。"""
        return _service(actor).list_shops()

    @router.post("/settings/shops")
    def add_shop(
        payload: TemuShopCreate, actor: Actor = Depends(actor_from_authorization)
    ) -> dict[str, Any]:
        """新增店铺：先拿这条 token 打一次网关，**验证通过才保存**并设为当前。"""
        try:
            return _service(actor).add_shop(payload.access_token, payload.mall_name, actor.id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/settings/shops/{shop_id}/activate")
    def activate_shop(
        shop_id: str, actor: Actor = Depends(actor_from_authorization)
    ) -> dict[str, Any]:
        """切换店铺：直接换成已保存的那条 token，不用重新输入。"""
        try:
            return _service(actor).activate_shop(shop_id, actor.id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.delete("/settings/shops/{shop_id}")
    def remove_shop(
        shop_id: str, actor: Actor = Depends(actor_from_authorization)
    ) -> dict[str, Any]:
        try:
            return _service(actor).remove_shop(shop_id, actor.id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/token/verify")
    def verify_token(
        refresh: bool = Query(default=False, description="true=跳过缓存，真去打接口"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).verify_token(refresh=refresh)
        except Exception as exc:  # noqa: BLE001 - 统一转成结构化 HTTP 错误
            raise _handle(exc) from exc

    # ---------- 草稿库 ----------

    @router.get("/draft-library")
    def draft_library(
        limit: int = Query(default=200, ge=1, le=500, description="聚合上限（全量），不是每页条数"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=100),
        source: str = Query(default="", description="ai / pod / direct（直链采集），留空=全部"),
        q: str = Query(default="", max_length=120, description="标题/货号/类目关键字"),
        item_offset: int = Query(
            default=0,
            ge=0,
            le=10000,
            description="每个任务内的起始下标：点「加载更多」时按一页（20）递增，用来取同一个批次里后面的商品",
        ),
        refresh: bool = Query(default=False, description="true=跳过缓存，强制重扫"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """聚合 AI 处理结果与 POD 成品，供发布页一键带入（服务端分页）。

        扫描任务/批次很贵，所以**全量聚合结果**按账号缓存 60 秒；
        来源筛选、关键字搜索、翻页都只在缓存上切片，翻页不会触发重扫。

        带 ``q`` 时走另一条路：普通聚合只取每个任务前 20 个商品，
        搜索必须把每个任务的任务项扫全，否则搜不到藏在后面的商品
        （见 ``scan_draft_library``）。
        """
        needle = str(q or "").strip()
        if needle:
            return _search_library(
                actor, needle, source=source, page=page, page_size=page_size, refresh=refresh
            )

        # 缓存要带上 item_offset：不同偏移拿的是不同那一页，共用缓存会串页
        key = (actor.id, limit, item_offset)
        now = time.time()
        cached: dict[str, Any] | None = None
        if not refresh:
            with _LIBRARY_CACHE_LOCK:
                hit = _LIBRARY_CACHE.get(key)
            if hit and now - hit[0] < _LIBRARY_CACHE_TTL:
                cached = hit[1]

        if cached is None:
            pod_service = pod_service_getter() if callable(pod_service_getter) else None
            cached = collect_all_draft_entries(
                product_processing=product_processing,
                pod_service=pod_service,
                actor=actor,
                limit=limit,
                item_offset=item_offset,
                include_counts=False,
            )
            with _LIBRARY_CACHE_LOCK:
                _LIBRARY_CACHE[key] = (now, cached)

        # 已经成功发布过的草稿从库里去掉：同一件商品不该让人再发一次。
        # 这里每次实时查（draft_id 有索引、量很小），发布完刷新就能立刻消失，
        # 不受上面 60 秒聚合缓存的影响。
        # 直链条目 id 是 direct:{draft_id}，和发布台账记的裸 draft_id 对不上，
        # 先按条目自己的 draft_id 映射成同一个 key 再比对。
        published = submission_ledger.published_draft_ids(database_path, actor.id)
        published_ids = {str(item) for item in published}

        def _published(item: dict[str, Any]) -> bool:
            if str(item.get("id") or "") in published_ids:
                return True
            draft_id = item.get("draft_id")
            return draft_id is not None and str(draft_id) in published_ids

        entries = [item for item in cached.get("entries", []) if not _published(item)]
        view = {**cached, "entries": entries}
        return paginate_draft_library(view, source=source, query=q, page=page, page_size=page_size)

    @router.post("/draft-library/invalidate")
    def invalidate_draft_library(
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """草稿池有变化（直接上架 / 撤回直链）时清掉自己的聚合缓存。

        聚合结果按 180 秒缓存，「直接上架」后如果等缓存过期，用户会以为没生效。
        """
        dropped = 0
        with _LIBRARY_CACHE_LOCK:
            for key in [item for item in _LIBRARY_CACHE if item[0] == actor.id]:
                _LIBRARY_CACHE.pop(key, None)
                dropped += 1
            for key in [item for item in _SEARCH_CACHE if item[0] == actor.id]:
                _SEARCH_CACHE.pop(key, None)
                dropped += 1
        return {"ok": True, "dropped": dropped}

    # ---------- 发布历史 ----------
    @router.get("/publish-history")
    def publish_history(
        status: str = Query(default="", description="success / failed，留空=全部"),
        q: str = Query(default="", description="搜标题 / 商品 id / 草稿 id / 类目名"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=200),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """成功与失败的发布记录分开取：成功看商品 id，失败看原因。"""
        submission_ledger.ensure_table(database_path)
        data = submission_ledger.list_history(
            database_path,
            actor.id,
            status=status,
            q=q,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        return {**data, "page": page, "page_size": page_size}

    @router.post("/publish-history/backfill")
    def backfill_publish_history(
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """补齐老记录的主图/类目名（2026-11-04 之前发布的记录没有这两列）。

        历史页发现有「有商品 id 但没图」的记录时才调；补到就写回台账，不会每次都打网关。
        """
        try:
            return _service(actor).backfill_history_display()
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    # ---------- 发布配套查询 ----------

    @router.get("/categories")
    def list_categories(
        parent_cat_id: int = Query(default=0, ge=0),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).categories(parent_cat_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/categories/refresh")
    def refresh_categories(
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """手动刷新类目树缓存（Temu 后台改完类目后不用等 TTL）。"""
        try:
            return _service(actor).refresh_categories()
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/categories/match")
    def match_category(
        payload: CategoryMatchRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).match_category(payload.search_text, payload.site_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/categories/{cat_id}/attributes")
    def category_attributes(
        cat_id: int,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).attributes(cat_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/parent-specs")
    def parent_specs(actor: Actor = Depends(actor_from_authorization)) -> dict[str, Any]:
        try:
            return _service(actor).parent_specs()
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/specs")
    def create_spec(
        payload: SpecCreateRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).create_spec(payload.parent_spec_id, payload.spec_name)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/accessories")
    def list_accessories(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        fuzzy_value: str = Query(default=""),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).accessories(page, page_size, fuzzy_value)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/freight-templates")
    def freight_templates(
        site_ids: str = Query(default="100", description="逗号分隔的站点 ID"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).freight_templates(_parse_ids(site_ids))
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/warehouses")
    def warehouses(
        site_ids: str = Query(default="100", description="逗号分隔的站点 ID"),
        supplier_id: int | None = Query(default=None, ge=1),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).warehouses(_parse_ids(site_ids), supplier_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    # ---------- 图片与发布请求体 ----------

    @router.post("/images/upload")
    def upload_image(
        payload: ImageUploadRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        try:
            return _service(actor).upload_image(
                payload.image,
                image_biz_type=payload.image_biz_type,
                size_mode=payload.size_mode,
                cate_id=payload.cate_id,
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/images/upload-detail")
    def upload_detail_image(
        payload: DetailImageUploadRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """详情图上传：服务端统一宽度后传 Temu（商详要求所有楼层等宽）。"""
        try:
            return _service(actor).upload_detail_image(
                payload.image,
                target_width=payload.target_width,
                cate_id=payload.cate_id,
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/images/upload-url")
    def upload_image_url(
        payload: ImageUploadUrlRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """服务端代下载公网图片后上传 Temu（草稿库外链图用）。"""
        try:
            return _service(actor).upload_image_from_url(
                payload.url,
                image_biz_type=payload.image_biz_type,
                size_mode=payload.size_mode,
                cate_id=payload.cate_id,
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/payload/build")
    def build_payload(
        payload: GoodsDraftInput,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """组装 goods.add 请求体；本接口不会提交发布。"""
        try:
            return _service(actor).build_goods_payload(payload)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/mandatory-check")
    def check_mandatory(
        payload: GoodsDraftInput,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """按类目必填配置校验当前表单（bg.glo.goods.catsmandatory.get）；不会提交商品。"""
        try:
            return _service(actor).check_mandatory(payload)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/goods")
    def search_goods(
        ext_code: str = Query(default="", description="SKC 货号"),
        title: str = Query(default="", description="商品标题（模糊）"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """查店铺里的商品（按 SKC 货号 / 标题）。发布后核对、查重都用它。"""
        try:
            return _service(actor).search_goods(
                ext_code=ext_code, title=title, page=page, page_size=page_size
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    # ⚠️ 必须放在 /goods/{product_id} 之前，否则 "low-stock" 会被当成 product_id
    @router.get("/goods/low-stock")
    def low_stock_goods(
        limit: int = Query(default=60, ge=1, le=300, description="最多返回多少个商品"),
        page_size: int = Query(default=20, ge=1, le=20, description="每页条数（网关上限 20）"),
        max_pages: int = Query(default=30, ge=1, le=50, description="最多翻几页"),
        only_zero: bool = Query(default=True, description="true=只列有 0 库存 SKU 的商品"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """待补库存清单：扫店铺商品，挑出库存为 0 的 SKU。

        只读：改库存接口（bg.btg.goods.stock.quantity.update）当前未开通，
        这里产出的是「去后台批量改」用的清单。
        """
        try:
            return _service(actor).low_stock_goods(
                limit=limit, page_size=page_size, max_pages=max_pages, only_zero=only_zero
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/goods/{product_id}")
    def goods_detail(
        product_id: int, actor: Actor = Depends(actor_from_authorization)
    ) -> dict[str, Any]:
        """商品详情（个别商品会返回「无权访问」，前端要能兜住）。"""
        try:
            return _service(actor).goods_detail(product_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/categories/{cat_id}/size-charts")
    def size_charts(
        cat_id: int, actor: Actor = Depends(actor_from_authorization)
    ) -> dict[str, Any]:
        """该类目是否需要尺码表（服装/鞋类需要，宠物用品等不需要 → 前端据此隐藏字段）。"""
        try:
            return _service(actor).size_charts(cat_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/size-charts/create")
    def size_chart_create(
        payload: SizeChartCreateRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """新增尺码表（实验性，参数按 sizecharts.get 返回镜像；被拒时把网关原话透传）。"""
        try:
            return _service(actor).create_size_chart(
                name=payload.name,
                class_id=payload.class_id,
                groups=payload.groups,
                elements=payload.elements,
                records=payload.records,
                body_elements=payload.body_elements,
                body_records=payload.body_records,
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/dimension-check")
    def dimension_check(
        payload: DimensionCheckRequest,
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """尺寸图检测提交（异步，返回 uniqueId）。"""
        try:
            return _service(actor).dimension_check(
                payload.image_url, mall_id=payload.mall_id, cat_id=payload.cat_id, class_id=payload.class_id
            )
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.get("/dimension-check/{unique_id}")
    def dimension_check_result(
        unique_id: str,
        mall_id: str = Query(default=""),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """查尺寸图检测结果。路径参数就是提交返回的 uniqueId（不是 taskId）。"""
        try:
            return _service(actor).dimension_check_result(unique_id, mall_id=mall_id)
        except Exception as exc:  # noqa: BLE001
            raise _handle(exc) from exc

    @router.post("/publish")
    def publish_goods(
        payload: GoodsDraftInput,
        force: bool = Query(default=False, description="true=跳过「24 小时内重复提交」拦截"),
        actor: Actor = Depends(actor_from_authorization),
    ) -> dict[str, Any]:
        """真正提交到 Temu 店铺（bg.glo.goods.add）。

        ⚠️ 有外部副作用：会在店铺里创建商品，且接口非幂等 —— 客户端内部不重试。
        前端必须先让用户确认再调用；同一条草稿 24 小时内重复提交返回 409，
        用户确认要重复上架时带 force=true。
        """
        try:
            # 发布前顺手核对一次服务商凭据（5 分钟内核对过就跳过，不额外耗时）：
            # 服务商换过 token 的话，这里会先换成新的，避免用户撞一次 403。
            _sync_gateway(actor)
            return _service(actor).publish_goods(payload, force=force)
        except Exception as exc:  # noqa: BLE001
            if _is_provider_credential_error(exc):
                # 本地存的那份被服务商作废了（重置 token / 停用 client）：
                # 忘掉指纹、立刻按服务器上的最新值覆盖，然后让用户重试一次。
                mark_provider_credentials_stale(database_path, actor.id)
                if _sync_gateway(actor, force=True):
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "error_code": "TEMU_CREDENTIAL_REFRESHED",
                            "message": (
                                "服务商凭据已过期，已自动更新为服务器上的最新值 —— "
                                "请再点一次「提交发布」。若仍失败，联系管理员确认服务商凭据是否已更换。"
                            ),
                        },
                    ) from exc
            raise _handle(exc) from exc

    return router


def _parse_ids(raw: str) -> list[int]:
    values: list[int] = []
    for chunk in str(raw or "").split(","):
        text = chunk.strip()
        if not text:
            continue
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError(f"站点 ID 不是整数：{text}") from exc
        if value > 0:
            values.append(value)
    return values or [100]
