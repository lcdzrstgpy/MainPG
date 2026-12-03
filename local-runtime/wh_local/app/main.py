from __future__ import annotations

import logging
import mimetypes
import os
import sys
import threading
import time

from collections.abc import Mapping
from contextlib import asynccontextmanager, closing
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger("wh_local.app")

from .activity import create_activity_router
from ..app_update import (
    ChangelogManager,
    ChangelogSettings,
    PatchManager,
    PatchSettings,
    UpdateManager,
    UpdateSettings,
    create_changelog_router,
    create_patch_router,
    create_router as create_update_router,
)
from ..config import (
    APP_VERSION,
    UPDATE_CHANGELOG_URL,
    UPDATE_ED25519_PUBLIC_KEY_B64,
    UPDATE_MANIFEST_ALLOWED_HOSTS,
    UPDATE_MANIFEST_URL,
    UPDATE_PATCH_MANIFEST_URL,
    default_config,
    ensure_data_dir_ready,
)
from ..customer.auth_service import SQLiteCustomerAuthService
from ..customer.collect_credentials import CollectCredentialsError, request_collect_credentials
from ..customer.contracts import CustomerAuthPermissionError
from ..customer.db_store import SQLiteCustomerSessionStore
from ..customer.email_sender import TencentCloudSESEmailSender
from ..customer.local_session import LocalSessionService
from ..customer.remote_client import CustomerAuthClient
from ..customer.routes import create_customer_router
from ..customer.session_keepalive import start_remote_session_keepalive
from ..customer.admin_proxy import create_admin_proxy_router
from ..business_sync_routes import create_business_sync_router
from ..migration_routes import create_migration_router
from ..pod_log_upload import PodLogUploadTask
from ..runtime_logs import runtime_log_dir
from ..data_collection import (
    DailySelectionActor,
    DailySelectionRouteDependencies,
    PluginOneBoundCaptureDependencies,
    register_daily_selection_routes,
    register_plugin_onebound_capture_routes,
)
from ..data_collection.provider import OneBound1688Provider
from ..data_collection.plugin_queue import DataCollectionPluginQueue
from ..data_collection.image_cache import PublicDailySelectionImageCache
from ..data_collection.shop_repository import ShopCollectionRepository
from ..data_collection.shop_routes import (
    ShopCollectionRouteDependencies,
    create_shop_collection_router,
)
from ..data_collection.shop_worker import ShopCollectionWorker
from ..db import init_db
from ..login_credentials import (
    LoginCredentialStore,
    create_router as create_login_credentials_router,
)
from ..modules.basic_settings.router import create_router as create_basic_settings_router
from ..modules.themes.router import create_themes_router
from ..modules.ai_service import create_router as create_ai_service_router
from ..modules.ai_service.temporary_cos import TemporaryCosStore
from ..modules.dashboard import create_router as create_dashboard_router
from ..modules.guide import create_router as create_guide_router
from ..modules.help_agent import create_router as create_help_agent_router
from ..messages import (
    AnnouncementSyncService,
    FeedbackReplySyncService,
    MessagesRepository,
    create_messages_router,
)
from ..modules.basic_settings.service import SystemConfigService
from ..modules.profit_activity import create_profit_activity_router, create_profit_activity_service
from ..modules.pod_customization import create_router as create_pod_customization_router
from ..modules.pod_customization.router import PodRequestLimitMiddleware
from ..modules.pod_customization.ai_runtime import PodCustomizationAiRuntime
from ..modules.pod_customization.remote_billing import (
    RemotePodBillingCoordinator,
    session_remote_token_resolver,
)
from ..modules.pod_customization.brief_runtime import PodBriefRuntime
from ..modules.pod_customization.composition_runtime import PodCompositionRuntime
from ..modules.pod_customization.replica_analysis_runtime import PodReplicaAnalysisRuntime
from ..modules.pod_customization.fission_runtime import PodFissionAnalysisRuntime
from ..modules.pod_customization.title_runtime import PodTitleRuntime
from ..modules.combo_kit import (
    create_combo_kit_router,
    register_combo_kit_exception_handlers,
)
from ..modules.combo_kit.ai_runtime import ComboKitAiRuntime
from ..modules.combo_kit.assets import ComboKitAssets
from ..modules.combo_kit.billing import (
    ComboKitBillingCoordinator,
    session_remote_token_resolver as combo_session_token_resolver,
)
from ..modules.combo_kit.repository import ComboKitRepository
from ..modules.combo_kit.worker import ComboKitTaskWorker
from ..modules.product_processing.api.router import create_product_processing_router
from ..modules.product_processing.domain.models import DailySelectionHandoffEnvelope
from ..modules.product_processing.infrastructure.assets import ProductProcessingAssets
from ..modules.product_processing.infrastructure.database import create_database
from ..modules.product_processing.infrastructure.repository import ProductProcessingRepository
from ..modules.product_processing.provider_config import register_system_config_db_path
from ..modules.product_processing.service import ProductProcessingService
from ..modules.product_processing.source_image_sync import SourceImageSyncWorker
from ..modules.temu_publish.router import create_temu_publish_router
from ..modules.clipforge import (
    ClipForgeService,
    create_router as create_clipforge_router,
    resolve_clipforge_build,
)
from ..price_verification import (
    PriceVerificationRouteDependencies,
    register_price_verification_routes,
)
from ..price_verification.contracts import PriceVerificationActor
from ..session import (
    Actor,
    actor_from_authorization,
    daily_selection_actor_from_authorization,
)

def _price_verification_actor(
    actor: Actor = Depends(actor_from_authorization),
) -> PriceVerificationActor:
    """Bridge the local host actor to the price-verification workspace."""
    return PriceVerificationActor(actor_id=actor.id, workspace_id=actor.workspace_id)



# 采集凭据下发要向服务端证明身份（会话 token）。具体解析器由 create_app() 绑定到
# customer_sessions；未绑定或取不到 token 时服务端会拒绝 —— 按设计 fail closed，
# 绝不回落到本地长期 OneBound 密钥。
_REMOTE_TOKEN_RESOLVER = None


def _provider_config(actor: DailySelectionActor) -> Mapping[str, Any]:
    """Resolve OneBound credentials from the platform collect-key service.

    The API key/secret never ship with the client software. Each collection
    obtains them from the server (which verifies the user account) using an
    RSA-wrapped one-time AES session key, so credentials stay out of the
    client's disk and source code. Failure to obtain the server grant fails
    closed; production and development runtimes never use a local long-lived
    OneBound key as a fallback.
    """
    config = default_config()
    token = ""
    if callable(_REMOTE_TOKEN_RESOLVER):
        try:
            token = str(_REMOTE_TOKEN_RESOLVER(actor) or "")
        except Exception:
            token = ""
    try:
        credentials = request_collect_credentials(
            base_url=config.customer_auth_base_url,
            account_id=actor.actor_id,
            username="",
            # OneBound 图搜是平台公共能力，只按有效账号校验。
            # 留空可避免本地 workspace_id 与服务端 workspace_code 表示不同
            # 时把已注册的新用户误判为未注册。
            workspace_code="",
            token=token,
        )
    except CollectCredentialsError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return {
        "api_key": credentials.get("api_key", ""),
        "api_secret": credentials.get("api_secret", ""),
        "base_url": credentials.get("base_url", ""),
        "enabled": True,
    }


def _provider_factory(config: Mapping[str, Any]) -> OneBound1688Provider:
    """Create the OneBound provider from resolved configuration."""
    return OneBound1688Provider(config)


def _clipforge_build_resolver(install_root: Path, data_root: Path) -> Any:
    """Resolve the one ClipForge app root for this process, on every call.

    Resolution order lives in ``wh_local.modules.clipforge.artifact``: packaged
    ``<install_root>/clipforge/app`` first, then the development pointer at
    ``<data_root>/clipforge/current.json``. Resolving lazily means a freshly
    published artifact is picked up without restarting MainPG.
    """

    def resolve() -> Any:
        return resolve_clipforge_build(install_root, data_root)

    return resolve


def _clipforge_reference_config() -> Path | None:
    """给 AI 视频 sidecar 定位 cos.local.json（参考图公网中转用）。

    速创这类异步接口的参考图必须由上游去抓，内联 base64 会被打回 500；sidecar 用这份
    对象存储配置把本地图换成临时公网 URL。复用媒体模块同一套查找顺序，找不到就返回 None
    （sidecar 会给出明确错误，而不是静默发一个抓不到的地址）。"""

    try:
        from wh_local.modules.product_processing.service import _cos_local_config_paths
    except Exception:  # noqa: BLE001 - 模块不可用不能让视频服务起不来
        return None
    for candidate in _cos_local_config_paths():
        if candidate.is_file():
            return candidate
    return None


def _clipforge_node_binary(install_root: Path) -> Path | str:
    """Use the Node runtime bundled next to packaged ClipForge when present."""
    sidecar_root = Path(install_root) / "clipforge"
    for name in ("node.exe", "node"):
        bundled = sidecar_root / name
        if bundled.is_file():
            return bundled
    return "node"


def _run_bounded_step(callback: Any, timeout_s: float = 5.0) -> None:
    """Run one shutdown step with its own timeout so a stuck step cannot block the next."""
    done = threading.Event()

    def _wrap() -> None:
        try:
            callback()
        except Exception:
            # 清理步骤均为尽力而为；失败交给下次启动的重建兜底。
            pass
        finally:
            done.set()

    threading.Thread(target=_wrap, daemon=True, name="mainpg-exit-step").start()
    done.wait(timeout=timeout_s)


def _compose_exit_cleanup(*callbacks: Any) -> Any:
    """Bounded composite cleanup run before the desktop hard exit.

    Cancelling in-flight product-processing work and reaping the ClipForge
    sidecar both have to happen before ``os._exit(0)``: a hard exit cannot be
    allowed to skip sidecar tree termination.
    """

    def cleanup() -> None:
        for callback in callbacks:
            _run_bounded_step(callback)

    return cleanup


class _RuntimeExitController:
    """Desktop-only: auto-terminate the backend after the frontend page closes.

    The frontend App root gives every browser tab a unique client ID, then uses
    ``navigator.sendBeacon`` to report heartbeats and ``bye`` on ``pagehide``.

    - Closing one tab only removes that client. A short grace window opens after
      the last tab closes; a fresh heartbeat from a reloaded page cancels it.
    - Fallback: stale clients are pruned after the idle timeout. The watchdog exits
      only when no live clients remain (browser crash / hard kill).

    Only enabled when ``WH_LOCAL_RUNTIME_EXIT_ON_CLOSE=1``, which is set by the
    desktop launcher (run_workbench.py / packaged MainPG.exe). The server runs
    uvicorn directly under systemd without that variable, so it never self-exits.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.monotonic()
        self._clients: dict[str, tuple[float, int | None]] = {}
        # 保留已关闭标签页最后一个事件序号，拦截网络乱序后晚到的旧心跳。
        self._closed_clients: dict[str, tuple[float, int]] = {}
        self._ever_connected = False
        self._bye_deadline: float | None = None
        self._watchdog: threading.Thread | None = None
        self._grace_s = float(os.environ.get("WH_LOCAL_RUNTIME_EXIT_GRACE_S", "60"))
        self._idle_s = float(os.environ.get("WH_LOCAL_RUNTIME_IDLE_TIMEOUT_S", "900"))
        self._interval_s = float(os.environ.get("WH_LOCAL_RUNTIME_WATCHDOG_INTERVAL_S", "2"))
        # 启动保护期：即便前端一直没上报首个心跳，也先等待这段时间。
        # 避免前端资源加载/初始化偶发延迟时，看门狗把刚启动的后端秒杀，
        # 造成用户看到“界面闪一下/无响应、后端端口没有”。
        self._startup_grace_s = float(os.environ.get("WH_LOCAL_RUNTIME_STARTUP_GRACE_S", "90"))
        self.enabled = os.environ.get("WH_LOCAL_RUNTIME_EXIT_ON_CLOSE", "0") == "1"
        # 确认真退出前执行的「取消运行中任务并结算」回调（仅桌面端注入）。
        self._on_before_exit: Any | None = None
        self._exit_cancel_s = float(os.environ.get("WH_LOCAL_RUNTIME_EXIT_CANCEL_S", "6"))
        # 有活跃处理任务时的退出宽限：关页/切标签被浏览器回收时不要把正在跑的任务杀掉。
        # 与产品处理侧的「关页面最多再跑 30 分钟」安全网对齐（默认 1800 秒）。
        self._busy_grace_s = float(os.environ.get("WH_LOCAL_RUNTIME_BUSY_EXIT_GRACE_S", "1800"))
        # 「是否有活跃任务」探针（桌面端注入 active_task_count）；未注入时按空闲处理。
        self._busy_probe: Any | None = None
        # 结算之后执行的「登出远端会话并撤销本地会话」回调（仅桌面端注入）。
        # 单独限时，避免被任务结算的耗时挤掉。
        self._on_release_sessions: Any | None = None
        self._release_sessions_s = float(os.environ.get("WH_LOCAL_RUNTIME_EXIT_RELEASE_S", "5"))
        # 「是不是有任务在跑」的探测；没接就按「没活儿」处理（保持原退出语义）。
        self._busy_checker: Any | None = None
        # 最近一次 HTTP 请求的时刻（monotonic）。任何请求都是「还有人在用」的证据，
        # 不必逐个模块去接任务计数：POD / 组合套装 / AI 视频的页面本来就在轮询。
        self._last_request_at: float = time.monotonic()
        # 墙钟锚点与休眠债：系统睡眠时 monotonic 可能停走也可能跳过，两种情况都不能
        # 把睡眠时间算成「没人用」。用墙钟跳变补偿。
        self._last_tick_wall: float = time.time()
        self._sleep_debt: float = 0.0

    def note_request(self) -> None:
        """记录一次 HTTP 请求到访（供中间件调用）。

        心跳信标只是「还在用」的证据之一，任何业务请求同样是证据。把这条接上，
        就不用为每个模块单独接任务计数了。
        """
        now = time.monotonic()
        with self._lock:
            if now > self._last_request_at:
                self._last_request_at = now

    def set_on_before_exit(self, callback: Any | None) -> None:
        """注入退出前回调；仅在真正决定退出（而非刷新重载）时执行一次。"""
        self._on_before_exit = callback

    def set_on_release_sessions(self, callback: Any | None) -> None:
        """注入「释放会话」回调；在取消/结算回调之后执行一次。"""
        self._on_release_sessions = callback

    def set_busy_probe(self, callback: Any | None) -> None:
        """注入「是否有活跃处理任务」探针（桌面端接 product_processing.active_task_count）。"""
        self._busy_probe = callback

    def _busy(self) -> bool:
        probe = self._busy_probe
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:
            # 探针失败按空闲处理：不能因为查不到状态就赖着不退。
            return False

    def is_exiting(self) -> bool:
        """是否已确认退出（已经收到最后一个页面的 bye，正在等退出宽限走完）。

        任务级自动暂停要在这个窗口里让位：退出前会执行「取消任务 + 按冻结积分 50% 结算」，
        那是 beforeunload 弹窗向用户承诺过的语义，不能被任务级的暂停抢先（否则同一个任务
        会时而「暂停（可继续）」、时而「取消（按 50% 收费）」，计费口径就不一致了）。
        """
        with self._lock:
            return self._bye_deadline is not None

    def start(self) -> None:
        if not self.enabled or self._watchdog is not None:
            return
        self._watchdog = threading.Thread(
            target=self._run_watchdog, name="mainpg-runtime-exit", daemon=True
        )
        self._watchdog.start()

    def touch(self, client_id: str, event_seq: int | None = None) -> None:
        if not self.enabled:
            return
        with self._lock:
            now = time.monotonic()
            closed = self._closed_clients.get(client_id)
            if event_seq is not None and closed is not None and event_seq <= closed[1]:
                return
            current = self._clients.get(client_id)
            if (
                event_seq is not None
                and current is not None
                and current[1] is not None
                and event_seq <= current[1]
            ):
                return
            self._closed_clients.pop(client_id, None)
            self._clients[client_id] = (now, event_seq)
            self._ever_connected = True
            # 页面刷新后新页面重新心跳，取消上一次关闭时排定的退出。
            self._bye_deadline = None

    def bye(self, client_id: str, event_seq: int | None = None) -> None:
        if not self.enabled:
            return
        with self._lock:
            now = time.monotonic()
            current = self._clients.get(client_id)
            closed = self._closed_clients.get(client_id)
            if event_seq is not None:
                if current is not None and current[1] is not None and event_seq <= current[1]:
                    return
                if closed is not None and event_seq <= closed[1]:
                    return
                self._closed_clients[client_id] = (now, event_seq)
            self._clients.pop(client_id, None)
            self._prune_stale_clients(now)
            # 其他标签页仍存活时不能退出；只有最后一个标签页关闭才开始倒计时。
            self._bye_deadline = (
                now + self._grace_s if self._ever_connected and not self._clients else None
            )

    def _prune_stale_clients(self, now: float) -> None:
        stale_clients = [
            (client_id, event_seq)
            for client_id, (heartbeat, event_seq) in self._clients.items()
            if now - heartbeat > self._idle_s
        ]
        for client_id, event_seq in stale_clients:
            self._clients.pop(client_id, None)
            if event_seq is not None:
                self._closed_clients[client_id] = (now, event_seq)
        stale_closed_ids = [
            client_id
            for client_id, (closed_at, _) in self._closed_clients.items()
            if now - closed_at > self._idle_s
        ]
        for client_id in stale_closed_ids:
            self._closed_clients.pop(client_id, None)

    def _run_watchdog(self) -> None:
        while True:
            time.sleep(self._interval_s)
            reason = self._exit_due(time.monotonic())
            if reason:
                self._exit(reason)

    def _exit_due(self, now: float) -> str | None:
        """根据当前状态判断是否应当退出；返回退出原因（None = 继续运行）。

        关页退出前先看有没有活跃任务：浏览器把后台标签回收/冻结、用户切走后
        pagehide 也会发 bye，若此时正在跑批量处理，直接退出会「取消任务 + 按 50%
        结算」，用户看到的就是处理中途突然掉线（2026-10-21 反馈）。
        有任务时把退出推迟到忙碌宽限之后；任务结束后下一轮自然退出。

        2026-10-22 合并时把开发线的两条补回：
        - 系统休眠/睡眠的墙钟跳变要从所有 monotonic 锚点上扣掉，否则合盖半小时
          回来，后端已经把自己判成「没人用」并退出了；
        - 「最近还有 HTTP 请求到访」也算有人用，兜住 POD / 组合套装 / AI 视频这些
          没有任务计数接口的模块。
        """
        with self._lock:
            wall = time.time()
            gap = wall - self._last_tick_wall
            self._last_tick_wall = wall
            if gap > self._interval_s * 5:
                self._started_at += gap
                self._last_request_at += gap
                for client_id, (heartbeat, event_seq) in list(self._clients.items()):
                    self._clients[client_id] = (heartbeat + gap, event_seq)
            self._prune_stale_clients(now)
            deadline = self._bye_deadline
            has_clients = bool(self._clients)
            ever_connected = self._ever_connected
            started_at = self._started_at
            last_request_at = self._last_request_at
        if deadline is not None and now >= deadline:
            if self._busy():
                with self._lock:
                    self._bye_deadline = now + self._busy_grace_s
                logger.info(
                    "runtime exit deferred: %ss grace because a processing task is still running",
                    int(self._busy_grace_s),
                )
                return None
            return "last frontend page closed"
        if not has_clients and deadline is None:
            if not ever_connected and now - started_at <= self._startup_grace_s:
                # 启动保护期内且从未连接过前端：不退出，给前端加载时间。
                return None
            if ever_connected or now - started_at > self._idle_s:
                if self._busy():
                    return None
                # 兜住没有任务计数接口的模块（POD / 组合套装 / AI 视频）：
                # 最近还有 HTTP 请求到访，就说明还有人在用。
                if now - last_request_at <= self._idle_s:
                    return None
                return "frontend heartbeat idle timeout"
        return None

    def _exit(self, reason: str) -> None:
        print(f"[runtime] exiting because {reason}", flush=True)
        # 窗口版没有控制台，print 看不到；退出原因必须落进 runtime.log，
        # 否则用户反馈「莫名掉线」时只能看到下一次启动、看不到上一次为什么退。
        logger.warning("runtime exiting because %s", reason)
        # 确认真退出前，先优雅取消仍 in-flight 的处理任务并按 50% 结算，
        # 使「关闭页面→任务取消/已取消+按冻结积分 50% 扣费」可达成。仅在真正
        # 决定退出（非刷新重载）时执行；回调带超时保护，绝不无限阻塞。
        self._run_before_exit()
        # 结算完成后再释放会话：远端 token 只存活在本进程内存里，进程一退出就无法
        # 再登出，远端会残留一个"活跃"平台会话，用户重开页面登录时会被单端登录拒绝。
        self._run_session_release()
        # 硬退出整个进程（含所有守护工作线程），释放被锁定的 MainPG.exe。
        os._exit(0)  # noqa: PLR1722 - deliberate hard exit on desktop page close

    def _run_before_exit(self) -> None:
        """在独立线程执行退出前回调，并限时等待，避免阻塞退出。"""
        self._run_limited(self._on_before_exit, self._exit_cancel_s, "mainpg-exit-cancel")

    def _run_session_release(self) -> None:
        """释放会话：登出远端平台会话并撤销本机本地会话。"""
        self._run_limited(self._on_release_sessions, self._release_sessions_s, "mainpg-exit-release")

    def _run_limited(self, callback: Any | None, timeout_s: float, thread_name: str) -> None:
        if callback is None:
            return
        done = threading.Event()

        def _wrap() -> None:
            try:
                callback()
            except Exception:
                # 取消/结算/登出均为尽力而为；失败交给对账 / 服务端 TTL 兜底。
                pass
            finally:
                done.set()

        threading.Thread(target=_wrap, daemon=True, name=thread_name).start()
        done.wait(timeout=timeout_s)


def create_app(database_path: Path | None = None) -> FastAPI:
    config = default_config()
    db_path = database_path or config.database_path
    # 启动自检：数据目录可写（E002）+ 老库迁移到固定 AppData 目录（打包版）。
    ensure_data_dir_ready(config, db_path)
    init_db(db_path)
    register_system_config_db_path(db_path)
    clipforge = ClipForgeService(
        build_resolver=_clipforge_build_resolver(config.install_root, config.data_dir),
        data_root=config.data_dir / "clipforge",
        node_binary=str(_clipforge_node_binary(config.install_root)),
        reference_config_resolver=_clipforge_reference_config,
    )

    update_manager = UpdateManager(
        UpdateSettings(
            current_version=config.app_version,
            manifest_url=UPDATE_MANIFEST_URL,
            allowed_hosts=UPDATE_MANIFEST_ALLOWED_HOSTS,
            public_key_b64=UPDATE_ED25519_PUBLIC_KEY_B64,
            runtime_root=config.runtime_root,
        )
    )
    patch_manager = PatchManager(
        PatchSettings(
            current_version=config.app_version,
            patch_manifest_url=UPDATE_PATCH_MANIFEST_URL,
            allowed_hosts=UPDATE_MANIFEST_ALLOWED_HOSTS,
            public_key_b64=UPDATE_ED25519_PUBLIC_KEY_B64,
            runtime_root=config.runtime_root,
            install_root=config.install_root,
        )
    )
    changelog_manager = ChangelogManager(
        ChangelogSettings(
            changelog_url=UPDATE_CHANGELOG_URL,
            allowed_hosts=UPDATE_MANIFEST_ALLOWED_HOSTS,
        )
    )

    @asynccontextmanager
    async def app_lifespan(runtime_app: FastAPI):
        # This method only starts daemon workers, so an offline release server
        # cannot delay or make the desktop runtime unhealthy.
        # 分步打点：让启动挂起时能从 runtime.log 精确定位卡在哪一步。
        logger.info("lifespan step: startup begin")
        session_keepalive = None
        update_manager.start_check()
        logger.info("lifespan step: update_manager started")
        patch_manager.start_check()
        logger.info("lifespan step: patch_manager started")
        shop_worker = getattr(runtime_app.state, "shop_collection_worker", None)
        pod_service = getattr(runtime_app.state, "pod_customization_service", None)
        pod_ai_runtime = getattr(runtime_app.state, "pod_customization_ai_runtime", None)
        pod_title_runtime = getattr(runtime_app.state, "pod_customization_title_runtime", None)
        pod_fission_analysis_runtime = getattr(runtime_app.state, "pod_customization_fission_analysis_runtime", None)
        messages_sync = getattr(runtime_app.state, "messages_sync", None)
        reply_sync = getattr(runtime_app.state, "reply_sync", None)
        clipforge_service = getattr(runtime_app.state, "clipforge_service", None)
        source_sync_worker = getattr(runtime_app.state, "source_image_sync_worker", None)
        pod_log_task = getattr(runtime_app.state, "pod_log_upload_task", None)
        team_rollup_task = getattr(runtime_app.state, "team_rollup_task", None)
        if team_rollup_task is not None:
            logger.info("lifespan step: starting team_rollup_task")
            team_rollup_task.start()
            logger.info("lifespan step: team_rollup_task started")
        auto_capture_task = getattr(runtime_app.state, "auto_capture_task", None)
        if auto_capture_task is not None:
            logger.info("lifespan step: starting auto_capture_task")
            auto_capture_task.start()
            logger.info("lifespan step: auto_capture_task started")
        if shop_worker is not None:
            logger.info("lifespan step: starting shop_worker")
            shop_worker.start()
            logger.info("lifespan step: shop_worker started")
        if messages_sync is not None:
            logger.info("lifespan step: starting messages_sync")
            messages_sync.start()
            logger.info("lifespan step: messages_sync started")
        if reply_sync is not None:
            logger.info("lifespan step: starting reply_sync")
            reply_sync.start()
            logger.info("lifespan step: reply_sync started")
        if clipforge_service is not None:
            # ClipForge 是可选子服务：它出任何问题都绝不能挡住主后端启动。
            # （打包进只读目录 / node 缺失 / 端口被占时 start() 会抛 OSError，
            #   裸调会击穿 lifespan → 整个 8010 起不来。）
            try:
                clipforge_status = clipforge_service.start()
                logger.info("lifespan step: clipforge state=%s message=%s", clipforge_status.state, clipforge_status.message)
            except Exception as exc:  # noqa: BLE001 - 子服务故障不得阻断主程序
                logger.warning("lifespan step: clipforge start failed (ignored): %s", exc)
        if source_sync_worker is not None:
            logger.info("lifespan step: starting source_image_sync_worker")
            source_sync_worker.start()
            logger.info("lifespan step: source_image_sync_worker started")
        if pod_log_task is not None:
            # 启动时必然还没有远端 token（它只存在进程内存），这次绝大多数情况直接跳过，
            # 不建线程、不阻塞：真正生效的是「登录成功后」那次触发（见 customer/routes.py）。
            logger.info("lifespan step: pod log upload due check -> %s", pod_log_task.run_if_due())
        # 远端会话保活：本地请求多走本地会话、不触达远端，闲置后远端会把会话判为
        # "失联"，此后同类设备的重复登录会**静默撤销**当前会话（用户表现为"登录态
        # 莫名其妙掉了"）。这里周期性地用活跃远端令牌做一次只读 /me，刷新远端
        # last_used_at，使重复登录被明确拒绝而不是顶掉当前会话。
        # 保活属可选增强，任何失败都不得阻断启动。
        try:
            session_keepalive = start_remote_session_keepalive(
                remote_customer_auth, customer_sessions, logger=logger
            )
            logger.info(
                "lifespan step: session keepalive -> %s",
                f"on({session_keepalive.interval_seconds}s)" if session_keepalive else "off",
            )
        except Exception as exc:  # noqa: BLE001 - 保活故障不得阻断主程序
            logger.warning("lifespan step: session keepalive start failed (ignored): %s", exc)
        logger.info("lifespan step: startup done, yielding")
        try:
            yield
        finally:
            if shop_worker is not None:
                shop_worker.close()
            if source_sync_worker is not None:
                source_sync_worker.close()
            if messages_sync is not None:
                messages_sync.stop()
            if reply_sync is not None:
                reply_sync.stop()
            # Stop the POD coordinator before closing the runtimes it submits
            # provider work to. Closing the runtimes first leaves old POD
            # futures alive long enough to write into the next app instance.
            if pod_service is not None:
                pod_service.close()
            if pod_title_runtime is not None:
                pod_title_runtime.close(wait=False, cancel_futures=True)
            if pod_fission_analysis_runtime is not None:
                pod_fission_analysis_runtime.close(wait=False, cancel_futures=True)
            if pod_ai_runtime is not None:
                pod_ai_runtime.close(wait=False, cancel_futures=True)
            if clipforge_service is not None:
                clipforge_service.stop()
            if session_keepalive is not None:
                session_keepalive.stop()

    app = FastAPI(
        title="H Smart Ecommerce Local Runtime",
        version=APP_VERSION,
        lifespan=app_lifespan,
    )
    app.add_middleware(PodRequestLimitMiddleware)
    # 预检/任务接口会返回整批商品与图片清单（多 SKU 时可达数 MB）；本地回环也值得压缩，
    # 显著降低 JSON 序列化后的传输与前端解析耗时。
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        # 鉴权走 Authorization: Bearer 头，不依赖 cookie；关闭 allow_credentials
        # 避免 Starlette 回显任意 Origin 并放行跨域带凭据请求（同源防护形同虚设）。
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 桌面端：前端页面关闭后自动终止后端进程（服务器环境不启用 watchdog）。
    runtime_exit = _RuntimeExitController()
    if runtime_exit.enabled:
        runtime_exit.start()
    app.state.runtime_exit = runtime_exit

    @app.post("/api/runtime/heartbeat")
    def runtime_heartbeat(
        client_id: str = Query(default="legacy", min_length=1, max_length=128),
        event_seq: int | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        runtime_exit.touch(client_id, event_seq)
        return {"ok": True}

    @app.post("/api/runtime/bye")
    def runtime_bye(
        client_id: str = Query(default="legacy", min_length=1, max_length=128),
        event_seq: int | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        runtime_exit.bye(client_id, event_seq)
        return {"ok": True}

    _register_frontend_shell(app)
    app.state.update_manager = update_manager
    app.state.patch_manager = patch_manager
    app.state.changelog_manager = changelog_manager
    app.include_router(create_update_router(update_manager))
    app.include_router(create_patch_router(patch_manager))
    app.include_router(create_changelog_router(changelog_manager))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        # 必须是 async：同步端点会被 FastAPI 丢进 anyio 线程池（默认 40 槽，与所有
        # 重任务共用）。低配机器跑 AI 出图 / POD 渲染时线程池被占满，探活请求排队，
        # 前端 4 秒超时即判「本地服务掉线」——2026-10-22 定位到的误报根因。
        # 这里函数体只拼一个 dict，不碰 DB、不碰磁盘，async 后连线程都不占。
        #
        # app_version 是给启动器用的：端口上如果跑着「上个版本」的旧进程，
        # 光看 database_path 完全一样，复用之后用户看到的就是旧界面
        # （2026-10-19 排查「升级后还是老样子」时确认的缺口）。
        # 必须是 async：同步 def 会占用 AnyIO 线程池（默认 40 个），批量处理时
        # 预览图/导出等同步请求把池子占满，探活排队超过前端 4 秒超时 → 误判掉线。
        return {"ok": True, "database_path": str(db_path), "app_version": APP_VERSION}

    if os.environ.get("WH_LOCAL_ENABLE_DEMO_PAGE", "").strip().lower() in {"1", "true", "yes"}:

        @app.get("/dev/customer-login-demo", response_class=HTMLResponse)
        def customer_login_demo() -> str:
            return CUSTOMER_LOGIN_DEMO_HTML

        @app.get("/dev/auth/{page_path:path}", response_class=HTMLResponse)
        def customer_auth_flow_demo(page_path: str = "login") -> str:
            return AUTH_FLOW_DEMO_HTML

    # 分站申请落在公告发布后台（wh-admin）的免登录接口上，与公告同步共用同一
    # 前缀（publish-api），因此复用 announce_base_url，不再单独加一份配置。
    remote_customer_auth = CustomerAuthClient(
        config.customer_auth_base_url,
        station_base_url=config.announce_base_url,
    )

    def _trigger_pod_log_upload() -> None:
        """POD 日志每日静默上传 + 计费账本对账：启动与每次登录成功后各做一次。

        日志上传零常驻：只在这一刻跑一次（登录时由 BackgroundTasks 在响应之后调），
        内部自带当天去重；取不到远端 token（还没登录）或还没到上传时刻就直接跳过。
        计费对账只处理「拿到远端凭证的那个用户」的未关单账，其余用户自动跳过。
        """
        task = getattr(app.state, "pod_log_upload_task", None)
        if task is not None:
            task.run_if_due()
        pod_service = getattr(app.state, "pod_customization_service", None)
        if pod_service is not None:
            try:
                pod_service.reconcile_billing_runs_once()
            except Exception:
                logger.warning("POD billing reconciliation failed after login", exc_info=True)


    customer_auth = (
        remote_customer_auth
        if remote_customer_auth.configured()
        else SQLiteCustomerAuthService(
            db_path,
            email_sender=TencentCloudSESEmailSender.from_env(),
            email_code_secret=os.environ.get("WH_EMAIL_CODE_SECRET", ""),
        )
    )
    customer_sessions = LocalSessionService(SQLiteCustomerSessionStore(db_path))
    app.include_router(
        create_customer_router(
            customer_auth,
            customer_sessions,
            on_login_success=_trigger_pod_log_upload,
        )
    )
    if remote_customer_auth.configured():
        app.include_router(create_admin_proxy_router(remote_customer_auth, customer_sessions))
    # 换机数据迁移：整库快照导出 / 导入（导入的库在下次启动、开库之前替换）。
    # service=clipforge：导入会覆盖它正在用的库与素材目录，先停后启。
    app.include_router(
        create_migration_router(
            config.data_dir, db_path, customer_sessions, service=clipforge
        )
    )
    # 日常在两台电脑间来回切换：只合并业务表，导入不重启、不覆盖本机更新的数据。
    app.include_router(create_business_sync_router(config.data_dir, db_path, customer_sessions))

    app.include_router(create_basic_settings_router(db_path))
    # 登录页「账号管理」：本地记住登录过的账号与（可选保存的）密码，DPAPI 加密
    # 存储于数据目录。登录页调用时用户尚未登录，因此不挂业务会话鉴权；服务仅
    # 监听回环地址，与本机浏览器存储同属「本机信任域」。
    app.include_router(
        create_login_credentials_router(
            LoginCredentialStore(config.data_dir / "login-credentials.bin")
        )
    )
    app.include_router(create_clipforge_router(clipforge))
    app.state.clipforge_service = clipforge
    # 新手引导配置：前端播放引导时读取，管理员在工作台里可视化编辑后写回。
    app.include_router(create_guide_router(db_path))
    # 主题商店资源：优先读运行根目录下的源码包(wh_local/data/themes)，打包构建
    # 时再回退到 PyInstaller 解包目录。客户端走公网下载，此路由仅服务端/开发机需要，
    # 找不到目录时挂空列表，不影响启动。
    _themes_candidates = [
        config.runtime_root / "wh_local" / "data" / "themes",
        Path(getattr(sys, "_MEIPASS", config.runtime_root)) / "wh_local" / "data" / "themes",
    ]
    themes_dir = next((p for p in _themes_candidates if p.is_dir()), Path("_no_themes_dir"))
    app.include_router(create_themes_router(themes_dir))
    ai_service_assets = config.data_dir / "ai-service" / "assets"
    app.include_router(
        create_ai_service_router(
            db_path,
            ai_service_assets,
            legacy_pod_enabled=False,
        )
    )
    app.include_router(create_help_agent_router(customer_sessions))
    pod_ai_runtime = PodCustomizationAiRuntime(image_workers=8, batch_workers=2)
    pod_title_runtime = PodTitleRuntime(executor_workers=8, provider_concurrency=8)
    pod_brief_runtime = PodBriefRuntime(executor_workers=2, provider_concurrency=2)
    pod_composition_runtime = PodCompositionRuntime(executor_workers=2, provider_concurrency=1)
    pod_replica_analysis_runtime = PodReplicaAnalysisRuntime(executor_workers=2, provider_concurrency=2)
    pod_fission_analysis_runtime = PodFissionAnalysisRuntime(executor_workers=2, provider_concurrency=2)
    remote_token_resolver = session_remote_token_resolver(customer_sessions)
    # 让 _provider_config 能拿到远端会话 token：collect-key 已改为按 token 认身份，
    # 没有 token 服务端会拒绝（fail closed）。
    global _REMOTE_TOKEN_RESOLVER
    _REMOTE_TOKEN_RESOLVER = remote_token_resolver
    pod_billing = RemotePodBillingCoordinator(
        remote_customer_auth,
        remote_token_resolver,
    )
    pod_router = create_pod_customization_router(
        db_path,
        db_path.parent / "pod-customization-assets",
        pod_ai_runtime,
        title_runtime=pod_title_runtime,
        brief_runtime=pod_brief_runtime,
        composition_runtime=pod_composition_runtime,
        analysis_runtime=pod_replica_analysis_runtime,
        fission_analysis_runtime=pod_fission_analysis_runtime,
        billing_coordinator=pod_billing,
    )
    app.include_router(pod_router)
    app.state.pod_customization_service = getattr(
        pod_router, "pod_customization_service"
    )
    app.state.pod_customization_ai_runtime = pod_ai_runtime
    app.state.pod_customization_title_runtime = pod_title_runtime
    app.state.pod_customization_brief_runtime = pod_brief_runtime
    app.state.pod_customization_composition_runtime = pod_composition_runtime
    app.state.pod_customization_replica_analysis_runtime = pod_replica_analysis_runtime
    app.state.pod_customization_fission_analysis_runtime = pod_fission_analysis_runtime

    # 商品组合套装：独立业务模块，与产品处理 / POD 完全隔离。
    combo_kit_repo = ComboKitRepository(db_path.parent / "combo-kit" / "combo_kit.sqlite3")
    combo_kit_assets = ComboKitAssets(db_path.parent / "combo-kit" / "assets")
    combo_kit_ai = ComboKitAiRuntime()
    combo_kit_billing = ComboKitBillingCoordinator(
        remote_customer_auth,
        combo_session_token_resolver(customer_sessions),
    )
    combo_kit_router = create_combo_kit_router(
        combo_kit_repo,
        combo_kit_assets,
        combo_kit_ai,
        combo_kit_billing,
        ComboKitTaskWorker(combo_kit_repo),
    )
    app.include_router(combo_kit_router)
    register_combo_kit_exception_handlers(app)

    @app.exception_handler(CustomerAuthPermissionError)
    async def _customer_auth_permission_handler(  # noqa: ARG001
        request: Request, exc: CustomerAuthPermissionError
    ) -> JSONResponse:
        """会话失效类 401 的全局兜底。

        POD / 商品处理 / combo_kit 的 ``_call`` 包装只捕
        ``CustomerBillingPermissionError``，而 ``CustomerAuthPermissionError``
        继承 ``PermissionError``、不在它们的兜底链里，会逃逸出路由变成 500。
        这里统一映回上游状态码 + 原文，让前端 transport/http/client.ts 的
        ``isSessionExpired()``（要求 ``status === 401`` 且 detail 命中会话关键词）
        能把用户送回登录页，而不是显示 500。

        不会泄露上游细节：能走到这里的基本是 ``_SESSION_FAILURE_DETAIL`` 白名单
        内的 4 个会话短语（账号操作类由 customer/routes.py 自行映射，不经过此处）。
        """
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    app.state.combo_kit_service = getattr(combo_kit_router, "combo_kit_service")
    app.state.combo_kit_task_worker = getattr(combo_kit_router, "combo_kit_worker")

    # Normal requests delete transient references immediately. This startup
    # construction sweep handles objects left by a prior interrupted process.
    runtime = SystemConfigService(db_path).get_runtime_config()
    TemporaryCosStore(runtime.cos).cleanup_stale()
    plugin_queue = DataCollectionPluginQueue(db_path)
    product_processing = _product_processing_service(db_path)
    app.state.product_processing_service = product_processing
    # Temu 商品发布配套 + 草稿库：依赖产品处理与 POD 服务，故在两者均就绪后注册。
    app.include_router(
        create_temu_publish_router(
            db_path,
            product_processing=product_processing,
            pod_service_getter=lambda: getattr(app.state, "pod_customization_service", None),
            # 服务商凭据由客户中心统一保管：登录后拉一次就能用（安装包不必带明文）
            remote_token_resolver=remote_token_resolver,
            customer_auth_base_url=config.customer_auth_base_url,
        )
    )
    # 源图同步只在建草稿时挂一次 BackgroundTask，进程重启后排队中的任务会永久丢失，
    # 行停在 pending、预检页图片出不来还会一直轮询。用常驻线程把漏掉的补跑完。
    app.state.source_image_sync_worker = SourceImageSyncWorker(product_processing)
    # 桌面端：确认退出（关闭页面页面不再恢复）前取消所有仍在处理的任务并按 50% 结算，
    # 使「关前端页 → 任务已取消 + 按冻结积分 50% 扣费」可达成。服务器环境 watchdog 未
    # 启用，该回调不被触发。
    runtime_exit.set_on_before_exit(
        _compose_exit_cleanup(product_processing.cancel_all_active_for_shutdown, clipforge.stop)
    )
    # 心跳中断≠用户走了：有任务在跑就别自杀，否则会把任务取消并按 50% 结算。
    runtime_exit.set_busy_probe(
        lambda: product_processing.active_task_count() > 0
    )
    # 桌面端：结算完成后登出远端平台会话并撤销本机本地会话。远端 token 只存在后端
    # 进程内存里，关页退出即丢失且用户再也无法主动登出；不在这里抢着登出，远端会残留
    # 一个"活跃"平台会话，导致用户重新打开页面登录时被单端登录限制拒绝。
    def _release_customer_sessions() -> None:
        remote_tokens = customer_sessions.release_all_sessions()
        if not remote_customer_auth.configured():
            return
        for remote_token in remote_tokens:
            try:
                remote_customer_auth.logout(remote_token)
            except Exception:
                # 单个 token 登出失败不影响其余 token；服务端 TTL 兜底。
                continue

    runtime_exit.set_on_release_sessions(_release_customer_sessions)
    # 任务级自动暂停让位给退出流程：工作台正在退出时，任务是「取消 + 按冻结积分 50% 结算」
    # （见 is_exiting 的说明），不能再被任务级的「页面离开暂停」抢先。
    product_processing.set_shutdown_probe(runtime_exit.is_exiting)
    # 有活跃处理任务时，关页退出要推迟（见 _RuntimeExitController._run_watchdog）：
    # 浏览器后台标签被回收/切走也会发 pagehide，不能让正在跑的批量任务被杀掉。
    runtime_exit.set_busy_probe(product_processing.active_task_count)
    app.include_router(
        create_product_processing_router(
            product_processing,
            customer_sessions=customer_sessions,
            remote_customer_auth=remote_customer_auth,
            with_lifespan=False,  # lifespan 由下方 /api 前缀的注册负责，防恢复任务双跑
        )
    )
    # 后端静态图床：生成图目录对外挂载（assets/outputs → /pp-media）。
    # 配合 WH_MEDIA_BASE_URL 可把生成图转成公开 URL 写进导入表，无需 COS 凭据。
    app.mount("/pp-media", StaticFiles(directory=product_processing.assets.output_root), name="pp-media")
    _register_data_collection(app, db_path, plugin_queue, product_processing)
    profit_activity_service = _register_profit_activity(app, db_path)
    app.include_router(
        create_product_processing_router(
            product_processing,
            customer_sessions=customer_sessions,
            remote_customer_auth=remote_customer_auth,
        ),
        prefix="/api",
    )

    # 工作台看板（/api/dashboard/overview）：前端已就绪；后端模块
    # wh_local/modules/dashboard/ 已随 merge/ui-optimize-bigdog-pod-0912 入库，恢复注册。
    app.include_router(create_dashboard_router(db_path))

    # 核价及货源模块
    _register_price_verification(
        app, db_path, config.data_dir, plugin_queue, product_processing,
        product_library_service=profit_activity_service,
    )

    # 货源与利润台账：核价采集 → 多货源 → 利润 → 入产品库（合并「货源成本/核价匹配」）
    from ..modules.sourcing_ledger.repository import SourcingLedgerRepository
    from ..modules.sourcing_ledger.routes import create_sourcing_ledger_router
    from ..modules.sourcing_ledger.service import SourcingLedgerService

    app.include_router(
        create_sourcing_ledger_router(
            SourcingLedgerService(
                SourcingLedgerRepository(db_path),
                profit_service=profit_activity_service,
            )
        ),
        prefix="/api",
    )

    # 订单利润：插件采集 Temu 订单 → 列表/详情合并 → 月度利润与当日预估
    from ..modules.order_profit.repository import OrderProfitRepository
    from ..modules.order_profit.routes import create_order_profit_router
    from ..modules.order_profit.service import OrderProfitService
    from ..modules.team_store.client import TeamApiClient

    def _team_remote_token(authorization: str | None) -> str:
        """从本地会话取出远端令牌，用于向团队服务登记店铺。"""
        text = str(authorization or "").strip()
        if not text.lower().startswith("bearer "):
            return ""
        token = text[7:].strip()
        if not token:
            return ""
        session = customer_sessions.store.get_session(token)
        return str(getattr(session, "remote_token", "") or "")

    order_profit_service = OrderProfitService(
        OrderProfitRepository(db_path),
        plugin_queue=plugin_queue,
    )
    app.include_router(
        create_order_profit_router(
            order_profit_service,
            team_client=TeamApiClient(config.team_api_base_url),
            remote_token_provider=_team_remote_token,
        ),
        prefix="/api",
    )

    # 成本桥接：向采集服务器拉取绑定店铺的链接数据，并回传填写的成本。
    from ..modules.bridge.client import BridgeApiClient
    from ..modules.bridge.routes import create_bridge_router

    app.include_router(
        create_bridge_router(
            BridgeApiClient(
                config.bridge_base_url,
                config.bridge_key,
                config.bridge_client_id,
                label=config.bridge_client_label,
            )
        ),
        prefix="/api",
    )

    # 自动同步：本机常驻时按间隔给已绑定店铺下发采集，用户无需点击。
    from ..modules.order_profit.auto_capture import AutoCaptureTask

    def _auto_capture_workspaces() -> list[str]:
        resolver = getattr(customer_sessions, "active_remote_sessions", None)
        workspace_ids: list[str] = []
        if callable(resolver):
            try:
                workspace_ids = [
                    str(workspace) for _user, workspace, _token in resolver() if str(workspace)
                ]
            except Exception:  # noqa: BLE001 - 取不到会话时退回默认工作区
                workspace_ids = []
        return workspace_ids or ["default"]

    app.state.order_profit_service = order_profit_service
    app.state.auto_capture_task = AutoCaptureTask(
        service=order_profit_service,
        workspaces=_auto_capture_workspaces,
    )

    # 每周六自动把店铺汇总提交到团队服务；其余时间由用户在采集页手动补交。
    from ..modules.team_store.sync import TeamRollupTask

    app.state.team_rollup_task = TeamRollupTask(
        repository=OrderProfitRepository(db_path),
        client=TeamApiClient(config.team_api_base_url),
        sessions=customer_sessions,
    )

    # 公告消息：从公告发布后台定时同步，前端右上角站内信读取。
    # 身份：同步时带上「远端会话令牌」作为真正身份，后台按令牌解析账号再做定向过滤。
    # account_id 由邮箱哈希推导、可被伪造，只能当兼容参数（新后台已忽略它）。

    def _remote_token_for_local_token(local_token: str) -> str:
        """本地会话令牌 -> 远端会话令牌（请求级同步用，身份精确）。

        必须走共享的 customer_sessions：远端令牌只存进程内存，
        新建 SQLiteCustomerSessionStore 实例是拿不到的。
        """
        try:
            session = customer_sessions.store.get_session(local_token or "")
        except Exception:
            return ""
        return (session.remote_token if session else "") or ""

    def _current_remote_token() -> str:
        """后台定时线程没有请求上下文时的回退：取最近一次登录且仍活跃的远端令牌。"""
        try:
            lister = getattr(customer_sessions.store, "active_remote_tokens", None)
            values = [str(t) for t in lister()] if callable(lister) else []
        except Exception:
            values = []
        return values[-1] if values else ""
    def _current_remote_account_id() -> str:
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT account_id FROM auth_accounts ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if row and row[0]:
                    return str(row[0])
                # 老版本登录镜像没有 auth_accounts 行：回退到 customer_users。
                row = conn.execute(
                    "SELECT remote_customer_id FROM customer_users ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                return str(row[0] or "") if row else ""
        except Exception:
            return ""

    messages_repository = MessagesRepository(db_path)
    messages_sync = AnnouncementSyncService(
        messages_repository,
        config.announce_base_url,
        interval_seconds=180,
        account_id_provider=_current_remote_account_id,
        auth_token_provider=_current_remote_token,
    )
    reply_sync = FeedbackReplySyncService(
        messages_repository,
        config.announce_base_url,
        interval_seconds=30,
        account_id_provider=_current_remote_account_id,
        auth_token_provider=_current_remote_token,
    )
    # POD 日志每日静默上传：只在「启动」与「登录成功」各触发一次，全程零常驻线程。
    # token 用同一套「最近活跃远端会话」provider（启动时必然为空 → 跳过，登录后才有值）。
    app.state.pod_log_upload_task = PodLogUploadTask(
        log_dir=runtime_log_dir(),
        token_provider=_current_remote_token,
        client_factory=lambda: remote_customer_auth,
    )
    app.include_router(
        create_messages_router(
            messages_repository,
            messages_sync,
            reply_sync,
            remote_token_provider=_remote_token_for_local_token,
        )
    )
    app.state.messages_sync = messages_sync
    app.state.reply_sync = reply_sync

    # 全局任务进度总览：顶部标签栏的「进度」按钮用。各模块的实例都挂在 app.state
    # 上，这里用 lambda 延迟取，避免注册顺序和实例创建顺序耦合。
    app.include_router(
        create_activity_router(
            product_processing_service=lambda: app.state.product_processing_service,
            pod_service=lambda: getattr(app.state, "pod_customization_service", None),
            combo_kit_service=lambda: getattr(app.state, "combo_kit_service", None),
        )
    )

    _warm_route_contexts(app)
    return app


# 启动时预热的路由前缀：这些是打开频率最高的页面（成品库 / 商品处理 / POD / 数据信息）。
# 每条只要打一次不带 token 的请求，走到 401 就够 —— 编译在依赖解析阶段已经发生。
_WARM_ROUTE_PATHS: tuple[str, ...] = (
    "/api/temu-publish/draft-library",
    "/api/product-processing/tasks/active-count",
    "/api/pod-customization/batches",
    "/api/sourcing-ledger/sites",
)


def _warm_route_contexts(app: Any) -> None:
    """把 FastAPI「首次访问某组路由要构建依赖上下文」的成本挪到启动阶段。

    实测：应用刚起来第一次打开成品库，`fastapi.routing._build_effective_context`
    就占 1.47 秒（按 router 分组，每组一次）—— 用户看到的是「加载慢」，
    实际是框架在编译依赖树，跟我们的聚合查询无关。预热后首次访问
    1.57s → 0.83s，剩下的才是真正要优化的业务耗时。

    只在同步上下文里跑（`create_app` 通常在 uvicorn 启动线程里调用）；
    已在事件循环里就跳过，别在这里跟调用方抢 loop。
    """
    if os.environ.get("WH_SKIP_ROUTE_WARM"):
        # 测试环境关掉：每个用例都 create_app 时，预热纯属浪费好几分钟
        return
    try:
        import asyncio

        import httpx
    except Exception:  # noqa: BLE001 - 预热失败不该挡住应用启动
        return

    async def _warm() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://warm.local") as client:
            for path in _WARM_ROUTE_PATHS:
                try:
                    # 不带 token → 依赖解析完就 401，不会真的查库或调网关
                    await client.get(path, timeout=10.0)
                except Exception:  # noqa: BLE001
                    continue

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(_warm())
        except Exception:  # noqa: BLE001
            pass


def _frontend_dist_dir() -> Path:
    """前端构建产物目录：源码运行定位 web-frontend/dist；打包后随程序分发。

    PyInstaller 打包后 ``__file__`` 位于打包资源（_MEIPASS）内，parents[3] 会解析错位，
    因此按优先级尝试：打包资源 web-frontend/dist（spec datas 打进 _internal）>
    可执行文件同目录 web-frontend/dist（onedir 分发包）> 源码 parents[3]。
    """
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bundled = Path(meipass) / "web-frontend" / "dist"
            if bundled.is_dir():
                return bundled
        beside_exe = Path(sys.executable).resolve().parent / "web-frontend" / "dist"
        if beside_exe.is_dir():
            return beside_exe
    return Path(__file__).resolve().parents[3] / "web-frontend" / "dist"


def _register_frontend_shell(app: FastAPI) -> None:
    """Expose the built workbench at the same local origin as the plugin API."""
    # 部分 Python 运行环境的 mimetypes 未内置字体类型，会以 application/octet-stream
    # 提供 woff2/woff/ttf/otf，导致个别浏览器拒绝加载 iconfont 而渲染出异常字形（乱码）。
    # 这里显式注册，确保字体以正确的 font/* MIME 返回。
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("font/woff", ".woff")
    mimetypes.add_type("font/ttf", ".ttf")
    mimetypes.add_type("font/otf", ".otf")
    # 同理：部分环境不认识 webp，会回退成 application/octet-stream。
    mimetypes.add_type("image/webp", ".webp")
    frontend_dist = _frontend_dist_dir()
    assets = frontend_dist / "assets"
    brand = frontend_dist / "brand"
    theme = frontend_dist / "theme"
    index = frontend_dist / "index.html"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="workbench-assets")
    if brand.is_dir():
        app.mount("/brand", StaticFiles(directory=brand), name="workbench-brand")
    if theme.is_dir():
        app.mount("/theme", StaticFiles(directory=theme), name="workbench-theme")

    # 浏览器缓存策略：Vite 对 /assets 下的 JS/CSS 等文件名带内容 hash，
    # 文件名改变才意味着新版本，因此可安全地长期缓存（immutable）；
    # 而 index.html 以及未 hash 的品牌/主题资源是版本入口，必须每次重新校验
    # （no-cache，借助 ETag/Last-Modified 命中 304），避免更新后浏览器仍展示旧界面。
    @app.middleware("http")
    async def frontend_cache_control(request: Request, call_next):
        # 任何请求到访都是「还有人在用」的证据：看门狗据此不自杀（心跳信标只是
        # 证据之一，POD / 组合套装 / AI 视频的页面没接任务计数，靠这条兜住）。
        # 这里走 app.state：本函数不是 create_app，闭包里拿不到 runtime_exit。
        exit_controller = getattr(app.state, "runtime_exit", None)
        if exit_controller is not None:
            exit_controller.note_request()
        response = await call_next(request)
        if request.method in ("GET", "HEAD"):
            path = request.url.path
            if path.startswith("/assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif path == "/" or path.startswith("/brand/") or path.startswith("/theme/"):
                response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/privacy", include_in_schema=False, response_class=HTMLResponse)
    def workbench_privacy():
        """隐私政策的本地入口：转发平台服务器页面，并把上一次成功的页面留存下来。

        产品约定（2026-11-03）：联网时展示服务端最新正文，断网时用本地留存副本兜底；
        客户端始终以 `/privacy` 新标签页打开，URL 与改造前一致。
        """
        # no-cache：页面内容随时可能被服务端改掉，浏览器不应自行缓存
        page = _fetch_privacy_page()
        if page is not None:
            return HTMLResponse(page, headers={"Cache-Control": "no-cache"})
        stale = _read_cached_privacy_page()
        if stale is not None:
            return HTMLResponse(stale, headers={"Cache-Control": "no-cache"})
        return HTMLResponse(
            "<h1>隐私政策暂时不可用</h1>"
            "<p>当前网络不可用，本地也还没有留存过副本，请接入网络后重新打开。</p>",
            status_code=503,
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/privacy.md", include_in_schema=False)
    def workbench_privacy_markdown():
        """服务端页面的「纯文本版本」：本地不存副本，直接跳平台服务器。"""
        from fastapi.responses import RedirectResponse

        return RedirectResponse(f"{_PRIVACY_PAGE_URL}.md", status_code=307)

    @app.get("/", include_in_schema=False, response_class=HTMLResponse)
    def workbench_root():
        if index.is_file():
            return FileResponse(index)
        return HTMLResponse(
            "<h1>工作台前端尚未构建</h1><p>请在 web-frontend 目录执行 npm run build。</p>",
            status_code=200,
        )


# ── 隐私政策页面：本地缓存转发 ────────────────────────────────────
# 页面本体由平台服务器托管（/privacy），本地只做 5 分钟缓存 + 断网兜底：
# 这样客户端点「隐私政策」仍然是原来的「新标签页打开 /privacy」，
# 联网看到的是服务端最新内容，断网看到的是上一次成功抓取的整页 HTML。
_PRIVACY_PAGE_URL = (
    os.environ.get("WH_LOCAL_PRIVACY_PAGE_URL", "").strip()
    or "https://workbench.haocoming.top/privacy"
)
_PRIVACY_PAGE_TIMEOUT_SECONDS = 5.0
_PRIVACY_PAGE_TTL_SECONDS = 300.0
_privacy_page_cache: dict[str, Any] = {"at": 0.0, "html": None}
_privacy_page_lock = threading.Lock()


def _read_cached_privacy_page() -> str | None:
    with _privacy_page_lock:
        return _privacy_page_cache["html"]


def _fetch_privacy_page() -> str | None:
    """拉一次远端页面；5 分钟内命中缓存。任何失败返回 None（调用方用旧副本兜底）。"""
    with _privacy_page_lock:
        cached = _privacy_page_cache["html"]
        fresh = cached is not None and (
            time.monotonic() - _privacy_page_cache["at"] < _PRIVACY_PAGE_TTL_SECONDS
        )
    if fresh:
        return cached
    try:
        import requests

        response = requests.get(_PRIVACY_PAGE_URL, timeout=_PRIVACY_PAGE_TIMEOUT_SECONDS)
        if response.status_code != 200 or not response.text.strip():
            return None
        page = response.text
    except Exception:  # noqa: BLE001 - 网络失败一律按「没有远端页面」处理
        return None
    with _privacy_page_lock:
        _privacy_page_cache["at"] = time.monotonic()
        _privacy_page_cache["html"] = page
    return page


def _register_data_collection(
    app: FastAPI,
    db_path: Path,
    plugin_queue: DataCollectionPluginQueue,
    product_processing: ProductProcessingService,
) -> None:
    """Register daily-selection routes with the host-owned adapters."""
    dependencies = DailySelectionRouteDependencies(
        resolve_actor=daily_selection_actor_from_authorization,
        provider_config_resolver=_provider_config,
        provider_factory=_provider_factory,
        database_path=db_path,
        plugin_queue=plugin_queue,
        plugin_draft_writer=product_processing,
        handoff_consumer=lambda handoffs: product_processing.consume_daily_selection_handoffs(
            [
                DailySelectionHandoffEnvelope.model_validate(
                    handoff.model_dump(mode="python")
                )
                for handoff in handoffs
            ]
        ),
        image_cache=PublicDailySelectionImageCache(),
    )
    register_daily_selection_routes(app.router, dependencies)
    app.state.plugin_onebound_capture_service = register_plugin_onebound_capture_routes(
        app.router,
        PluginOneBoundCaptureDependencies(
            plugin_queue=plugin_queue,
            provider_config_resolver=_provider_config,
            provider_factory=_provider_factory,
            draft_writer=product_processing,
            database_path=str(db_path),
            resolve_actor=daily_selection_actor_from_authorization,
        ),
    )
    shop_repository = ShopCollectionRepository(db_path)
    shop_worker = ShopCollectionWorker(
        repository=shop_repository,
        provider_config_resolver=_provider_config,
        provider_factory=_provider_factory,
        intake_shop_candidate=product_processing.intake_shop_candidate,
    )
    app.state.shop_collection_worker = shop_worker
    app.include_router(
        create_shop_collection_router(
            ShopCollectionRouteDependencies(
                resolve_actor=daily_selection_actor_from_authorization,
                database_path=db_path,
                provider_config_resolver=_provider_config,
                worker=shop_worker,
                repository=shop_repository,
            )
        )
    )


def _register_profit_activity(app: FastAPI, db_path: Path) -> Any:
    """Register profit-activity routes against the shared runtime database."""
    service = create_profit_activity_service(db_path)
    app.include_router(create_profit_activity_router(service, db_path), prefix="/api")
    return service


def _product_processing_service(db_path: Path) -> ProductProcessingService:
    """Create the downstream owner once; data collection only sends handoffs to it."""
    database_url = f"sqlite:///{db_path.resolve().as_posix()}"
    return ProductProcessingService(
        ProductProcessingRepository(create_database(database_url)),
        ProductProcessingAssets(db_path.parent / "product-processing-assets"),
    )


def _register_price_verification(
    app: FastAPI,
    db_path: Path,
    data_dir: Path,
    plugin_queue: DataCollectionPluginQueue,
    product_processing: ProductProcessingService | None = None,
    product_library_service: Any | None = None,
) -> None:
    """Register read-only price-verification routes with host-owned adapters."""
    dependencies = PriceVerificationRouteDependencies(
        resolve_actor=_price_verification_actor,
        database_path=db_path,
        output_root=data_dir / "price-verification",
        provider_config_resolver=_provider_config,
        provider_factory=_provider_factory,
        plugin_queue=plugin_queue,
        draft_writer=(
            lambda payload: product_processing.create_draft(dict(payload))
            if product_processing is not None
            else None
        ),
        history_source_lookup=(
            lambda requests, workspace_id: product_processing.latest_completed_sources_by_title(
                requests, workspace_id
            )
            if product_processing is not None
            else {}
        ),
        product_library_service=product_library_service,
    )
    register_price_verification_routes(app.router, dependencies)
    _migrate_sourcing_ledger(db_path)
    _backfill_price_verification_to_product_library(db_path, plugin_queue, product_library_service)


def _migrate_sourcing_ledger(db_path: Path) -> None:
    """启动时准备货源台账：建表 + 把旧 skc_source_links 一次性迁入多货源表。

    幂等：迁移标记写在 sourcing_ledger_state，重复启动只做一次。
    """
    try:
        from ..modules.sourcing_ledger.repository import SourcingLedgerRepository
        from ..modules.sourcing_ledger.service import SourcingLedgerService

        repository = SourcingLedgerRepository(db_path)
        service = SourcingLedgerService(repository)
        for workspace_id in repository.distinct_workspaces() or ["default"]:
            result = service.migrate_legacy_sources(workspace_id)
            if result["migrated"]:
                logger.info(
                    "sourcing ledger: %s legacy source link(s) migrated (workspace=%s)",
                    result["migrated"],
                    workspace_id,
                )
            ingested = service.backfill_existing_captures(workspace_id)
            if ingested["chunks"]:
                logger.info(
                    "sourcing ledger: %s existing capture chunk(s) backfilled (workspace=%s)",
                    ingested["chunks"],
                    workspace_id,
                )
            attributes = service.backfill_sku_attributes(workspace_id)
            if attributes:
                logger.info(
                    "sourcing ledger: %s declared SKU attribute(s) backfilled (workspace=%s)",
                    attributes,
                    workspace_id,
                )
            seeded = service.ensure_collected_sources(workspace_id)
            if seeded:
                logger.info(
                    "sourcing ledger: %s collected source(s) seeded (workspace=%s)",
                    seeded,
                    workspace_id,
                )
    except Exception:  # noqa: BLE001 - 台账迁移失败不能阻断启动
        logger.warning("sourcing ledger migration failed", exc_info=True)


def _backfill_price_verification_to_product_library(
    db_path: Path,
    plugin_queue: DataCollectionPluginQueue | None,
    product_library_service: Any | None,
) -> None:
    """Startup backfill: sync already-associated retained SKCs into the product library."""
    if product_library_service is None:
        return
    try:
        from ..price_verification.repository import PriceVerificationRepository
        from ..price_verification.sourcing.service import SourcingService
        from ..price_verification.plugin.shared_gateway import SharedPluginGateway

        sourcing = SourcingService(
            repository=PriceVerificationRepository(db_path),
            plugin_gateway=SharedPluginGateway(
                plugin_queue or DataCollectionPluginQueue(db_path)
            ),
            product_library_service=product_library_service,
        )
        synced = sourcing.sync_all_to_product_library()
        if synced:
            logger.info("price-verification backfill: %s products synced to library", synced)
    except Exception:
        # Backfill is best-effort; runtime link/unlink sync still covers new data.
        pass



app = create_app()


CUSTOMER_LOGIN_DEMO_HTML = """
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>W-H 登录链路临时演示页</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      padding: 42px 18px;
      color: #08213f;
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background:
        radial-gradient(circle at 12% 12%, rgba(40, 222, 195, .22), transparent 28rem),
        radial-gradient(circle at 84% 16%, rgba(21, 151, 255, .18), transparent 24rem),
        #eaf7ff;
    }
    .wrap { max-width: 1060px; margin: 0 auto; }
    .hero, .card {
      background: rgba(255, 255, 255, .92);
      border: 1px solid #bfe8ff;
      border-radius: 24px;
      box-shadow: 0 24px 60px rgba(38, 92, 128, .16);
    }
    .hero { padding: 34px; margin-bottom: 22px; }
    h1 { margin: 0 0 12px; font-size: clamp(32px, 5vw, 52px); letter-spacing: -0.04em; }
    h2 { margin: 0 0 18px; font-size: 24px; }
    p { line-height: 1.7; color: #57708d; }
    .badge {
      display: inline-flex;
      padding: 9px 14px;
      border-radius: 999px;
      color: #057052;
      background: #dcfce7;
      font-weight: 800;
      margin-bottom: 16px;
    }
    .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; }
    .card { padding: 26px; }
    label { display: block; font-weight: 800; color: #31506d; margin: 14px 0 8px; }
    input {
      width: 100%;
      height: 48px;
      border: 1px solid #b7d7ed;
      border-radius: 14px;
      padding: 0 14px;
      font-size: 16px;
      outline: none;
      background: #f8fcff;
    }
    input:focus { border-color: #1597ff; box-shadow: 0 0 0 4px rgba(21, 151, 255, .12); }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    button {
      border: 0;
      border-radius: 999px;
      padding: 13px 18px;
      color: white;
      font-weight: 900;
      font-size: 15px;
      cursor: pointer;
      background: linear-gradient(135deg, #1597ff, #28dec3);
      box-shadow: 0 12px 28px rgba(21, 151, 255, .22);
    }
    button.secondary { background: #eaf3fb; color: #31506d; box-shadow: none; }
    button.danger { background: linear-gradient(135deg, #ff5c70, #ff8a8a); }
    .actions { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 20px; }
    .status {
      margin-top: 18px;
      border-radius: 18px;
      padding: 14px 16px;
      background: #f1f9ff;
      border: 1px solid #d3ecff;
      color: #31506d;
      min-height: 54px;
      white-space: pre-wrap;
    }
    .status.ok { border-color: #bbf7d0; background: #f0fdf4; color: #166534; }
    .status.err { border-color: #fecdd3; background: #fff1f2; color: #be123c; }
    pre {
      max-height: 430px;
      overflow: auto;
      border-radius: 18px;
      padding: 18px;
      color: #d9efff;
      background: #071426;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .kv { display: grid; gap: 10px; margin-top: 12px; }
    .kv div {
      display: flex;
      justify-content: space-between;
      gap: 16px;
      padding: 10px 12px;
      border-radius: 12px;
      background: #f6fbff;
      color: #31506d;
    }
    code { background: #e8f4ff; padding: 2px 6px; border-radius: 8px; }
    @media (max-width: 820px) { .grid, .row { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
  <main class="wrap">
    <section class="hero">
      <div class="badge">真实服务器链路演示</div>
      <h1>Customer 登录验证页</h1>
      <p>
        这个临时页面调用当前工作台后端 <code>/api/customer/login</code>。
        后端会继续调用远端账号服务 <code>https://workbench.haocoming.top/auth-api</code>，
        成功后返回本地业务 token：<code>wh_local_***</code>。页面会自动打码 token。
        如通过 Nginx 前缀代理演示，可使用 <code>?api=/local-api</code>。
      </p>
    </section>

    <section class="grid">
      <div class="card">
        <h2>1. 注册 / 登录 / 密码</h2>
        <div class="row">
          <div>
            <label for="username">username</label>
            <input id="username" placeholder="输入演示账号" autocomplete="username" />
          </div>
          <div>
            <label for="password">password</label>
            <input id="password" placeholder="登录密码 / 当前密码" type="password" autocomplete="current-password" />
          </div>
          <div>
            <label for="email">email</label>
            <input id="email" placeholder="注册或找回密码邮箱" autocomplete="email" />
          </div>
          <div>
            <label for="newPassword">new password</label>
            <input id="newPassword" placeholder="修改/重置后的新密码" type="password" autocomplete="new-password" />
          </div>
          <div style="grid-column: 1 / -1;">
            <label for="resetToken">reset token</label>
            <input id="resetToken" placeholder="点击忘记密码后自动填入；未来会改成邮箱链接" />
          </div>
        </div>
        <div class="actions">
          <button class="secondary" onclick="registerAccount()">注册</button>
          <button onclick="login()">登录</button>
          <button class="secondary" onclick="forgotPassword()">忘记密码</button>
          <button class="secondary" onclick="resetPassword()">重置密码</button>
          <button class="secondary" onclick="changePassword()">修改密码</button>
          <button class="secondary" onclick="me()">验证 me</button>
          <button class="danger" onclick="logout()">退出登录</button>
        </div>
        <div id="status" class="status">等待操作。请手动输入账号密码，页面不会内置真实密码。</div>
        <div class="kv">
          <div><strong>本地 token</strong><span id="localToken">未登录</span></div>
          <div><strong>远端 token</strong><span id="remoteToken">未登录</span></div>
          <div><strong>角色</strong><span id="role">-</span></div>
          <div><strong>工作区</strong><span id="workspace">-</span></div>
        </div>
      </div>

      <div class="card">
        <h2>2. 接口输出</h2>
        <pre id="output">{}</pre>
      </div>
    </section>
  </main>

  <script>
    const apiBase = (new URLSearchParams(location.search).get("api") || "").replace(/\\/$/, "");
    let localToken = sessionStorage.getItem("wh_demo_token") || "";

    function maskToken(value) {
      if (!value) return "";
      return value.slice(0, 9) + "***" + value.slice(-6);
    }

    function setStatus(message, type = "") {
      const el = document.getElementById("status");
      el.className = "status " + type;
      el.textContent = message;
    }

    function showOutput(method, path, status, body) {
      const safe = JSON.parse(JSON.stringify(body || {}));
      if (safe.token) safe.token = maskToken(safe.token);
      if (safe.reset_token) safe.reset_token = maskToken(safe.reset_token);
      if (safe.raw && safe.raw.reset_token) safe.raw.reset_token = maskToken(safe.raw.reset_token);
      if (safe.raw && safe.raw.raw && safe.raw.raw.reset_token) safe.raw.raw.reset_token = maskToken(safe.raw.raw.reset_token);
      if (safe.account && safe.account.remote_token) safe.account.remote_token = maskToken(safe.account.remote_token);
      if (safe.account && safe.account.raw && safe.account.raw.token) safe.account.raw.token = maskToken(safe.account.raw.token);
      document.getElementById("output").textContent = method + " " + path + "\\nHTTP " + status + "\\n\\n" + JSON.stringify(safe, null, 2);
    }

    function updateSummary(body) {
      const account = body.account || body || {};
      const remoteToken = account.remote_token || (account.raw && account.raw.token) || "";
      document.getElementById("localToken").textContent = localToken ? maskToken(localToken) : "未登录";
      document.getElementById("remoteToken").textContent = remoteToken ? maskToken(remoteToken) : "无";
      document.getElementById("role").textContent = account.role || body.role || "-";
      document.getElementById("workspace").textContent = account.workspace_code || body.workspace_code || "-";
    }

    async function request(method, path, body) {
      const headers = {"Content-Type": "application/json"};
      if (localToken) headers.Authorization = "Bearer " + localToken;
      const url = apiBase + path;
      const response = await fetch(url, {method, headers, body: body ? JSON.stringify(body) : undefined});
      let data = {};
      try { data = await response.json(); } catch (_) { data = {detail: await response.text()}; }
      showOutput(method, url, response.status, data);
      if (!response.ok) throw new Error(data.detail || data.message || "请求失败");
      return data;
    }

    async function login() {
      try {
        const username = document.getElementById("username").value.trim();
        const password = document.getElementById("password").value;
        if (!username || !password) throw new Error("请输入账号和密码");
        const data = await request("POST", "/api/customer/login", {username, password});
        localToken = data.token || "";
        sessionStorage.setItem("wh_demo_token", localToken);
        updateSummary(data);
        setStatus("登录成功：工作台已返回 wh_local 本地业务 token。", "ok");
      } catch (err) {
        setStatus("登录失败：" + err.message, "err");
      }
    }

    async function registerAccount() {
      try {
        const username = document.getElementById("username").value.trim();
        const email = document.getElementById("email").value.trim();
        const password = document.getElementById("password").value;
        if (!username || !password) throw new Error("请输入账号和密码");
        const data = await request("POST", "/api/customer/register", {
          username,
          email,
          password,
          role: "operator",
          workspace_code: "wh_demo",
          workspace_name: "真实服务器演示工作区"
        });
        setStatus("注册成功：现在可以用这个账号登录。", "ok");
        updateSummary(data.raw || {});
      } catch (err) {
        setStatus("注册失败：" + err.message, "err");
      }
    }

    async function forgotPassword() {
      try {
        const username = document.getElementById("username").value.trim();
        const email = document.getElementById("email").value.trim();
        if (!username && !email) throw new Error("请输入账号或邮箱");
        const data = await request("POST", "/api/customer/forgot-password", {username, email});
        const resetToken = data.raw && data.raw.raw && data.raw.raw.reset_token || data.raw && data.raw.reset_token || "";
        if (resetToken) {
          document.getElementById("resetToken").value = resetToken;
          setStatus("已生成一次性 reset token，并自动填入。开发阶段直接展示；正式阶段会发到邮箱。", "ok");
        } else {
          setStatus("如果账号存在，系统已生成重置凭证。", "ok");
        }
      } catch (err) {
        setStatus("忘记密码请求失败：" + err.message, "err");
      }
    }

    async function resetPassword() {
      try {
        const resetToken = document.getElementById("resetToken").value.trim();
        const newPassword = document.getElementById("newPassword").value;
        if (!resetToken || !newPassword) throw new Error("请输入 reset token 和新密码");
        const data = await request("POST", "/api/customer/reset-password", {reset_token: resetToken, new_password: newPassword});
        localToken = "";
        sessionStorage.removeItem("wh_demo_token");
        updateSummary(data);
        setStatus("密码重置成功：旧登录态已失效，请用新密码重新登录。", "ok");
      } catch (err) {
        setStatus("重置密码失败：" + err.message, "err");
      }
    }

    async function changePassword() {
      try {
        const username = document.getElementById("username").value.trim();
        const currentPassword = document.getElementById("password").value;
        const newPassword = document.getElementById("newPassword").value;
        if (!username || !currentPassword || !newPassword) throw new Error("请输入账号、当前密码和新密码");
        const data = await request("POST", "/api/customer/change-password", {
          username,
          current_password: currentPassword,
          new_password: newPassword
        });
        localToken = "";
        sessionStorage.removeItem("wh_demo_token");
        updateSummary(data);
        setStatus("修改密码成功：旧登录态已失效，请用新密码重新登录。", "ok");
      } catch (err) {
        setStatus("修改密码失败：" + err.message, "err");
      }
    }

    async function me() {
      try {
        if (!localToken) throw new Error("请先登录");
        const data = await request("GET", "/api/customer/me");
        updateSummary(data);
        setStatus("me 查询成功：token 有效。", "ok");
      } catch (err) {
        setStatus("me 查询失败：" + err.message, "err");
      }
    }

    async function logout() {
      try {
        if (!localToken) throw new Error("当前没有 token");
        const data = await request("POST", "/api/customer/logout");
        localToken = "";
        sessionStorage.removeItem("wh_demo_token");
        updateSummary(data);
        setStatus("已退出登录：本地 token 已失效。", "ok");
      } catch (err) {
        setStatus("退出失败：" + err.message, "err");
      }
    }

    document.getElementById("localToken").textContent = localToken ? maskToken(localToken) : "未登录";
  </script>
</body>
</html>
"""


AUTH_FLOW_DEMO_HTML = """
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>W-H 账号登录临时前端</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      color: #1d1d1f;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: #f5f5f7;
    }
    a { color: #06c; text-decoration: none; font-weight: 500; cursor: pointer; }
    a:hover { text-decoration: underline; }
    .shell { min-height: 100vh; display: grid; place-items: center; padding: 40px 20px; }
    .layout {
      width: min(980px, 100%);
      display: grid;
      grid-template-columns: .9fr 1fr;
      gap: 18px;
      align-items: stretch;
    }
    .brand, .panel {
      background: rgba(255, 255, 255, .96);
      border: 1px solid rgba(0, 0, 0, .08);
      border-radius: 28px;
      box-shadow: 0 18px 46px rgba(0, 0, 0, .08);
    }
    .brand {
      padding: 40px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      min-height: 610px;
    }
    .panel { padding: 42px; }
    .badge {
      display: inline-flex;
      width: fit-content;
      padding: 7px 12px;
      border-radius: 999px;
      color: #1d1d1f;
      background: #f5f5f7;
      border: 1px solid rgba(0, 0, 0, .08);
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 26px;
    }
    h1 {
      margin: 0 0 18px;
      font-size: clamp(40px, 5vw, 58px);
      letter-spacing: -0.055em;
      line-height: 1.04;
      font-weight: 700;
    }
    h2 { margin: 0 0 10px; font-size: 34px; letter-spacing: -0.045em; font-weight: 700; }
    p { color: #6e6e73; line-height: 1.65; font-size: 15px; }
    .steps { display: grid; gap: 10px; margin-top: 30px; }
    .step {
      display: flex; gap: 12px; align-items: center;
      padding: 12px 0;
      color: #515154;
      border-top: 1px solid rgba(0, 0, 0, .08);
    }
    .step b {
      display: grid; place-items: center; flex: 0 0 26px; height: 26px;
      border-radius: 999px; color: #fff; background: #1d1d1f;
      font-size: 13px;
      font-weight: 600;
    }
    label { display: block; margin: 18px 0 8px; color: #1d1d1f; font-size: 13px; font-weight: 600; }
    input, select {
      width: 100%; height: 52px; padding: 0 15px; border-radius: 12px;
      border: 1px solid #d2d2d7; outline: none; background: #fff; font-size: 17px;
      color: #1d1d1f;
    }
    input:focus, select:focus { border-color: #0071e3; box-shadow: 0 0 0 4px rgba(0, 113, 227, .14); }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    .actions { display: flex; flex-wrap: wrap; gap: 14px; margin-top: 24px; align-items: center; }
    button {
      border: 0; border-radius: 999px; padding: 12px 22px; min-height: 44px;
      color: #fff; font-weight: 600; font-size: 15px; cursor: pointer;
      background: #0071e3;
      box-shadow: none;
    }
    button:hover { background: #0077ed; }
    button.secondary { color: #06c; background: transparent; padding-left: 0; padding-right: 0; }
    button.secondary:hover { background: transparent; text-decoration: underline; }
    button.danger { background: #ff3b30; }
    .status {
      margin-top: 22px; min-height: 48px; padding: 13px 15px; border-radius: 14px;
      white-space: pre-wrap; background: #f5f5f7; border: 1px solid rgba(0, 0, 0, .08); color: #515154;
      font-size: 14px;
    }
    .status.ok { border-color: #b7e4c7; background: #f1fbf4; color: #146c2e; }
    .status.err { border-color: #ffd0d2; background: #fff2f2; color: #b00020; }
    .kv { display: grid; gap: 10px; margin-top: 18px; }
    .kv div {
      display: flex; justify-content: space-between; gap: 16px;
      padding: 13px 0; color: #515154; border-bottom: 1px solid rgba(0, 0, 0, .08);
    }
    pre {
      max-height: 220px; overflow: auto; padding: 15px; border-radius: 14px;
      color: #f5f5f7; background: #1d1d1f; white-space: pre-wrap; word-break: break-word;
      font-size: 12px;
    }
    code { background: #f5f5f7; padding: 2px 6px; border-radius: 7px; color: #515154; }
    .hidden { display: none; }
    .topline { display: flex; justify-content: space-between; gap: 16px; align-items: center; margin-bottom: 20px; }
    @media (max-width: 900px) {
      .shell { padding: 18px; }
      .layout { grid-template-columns: 1fr; }
      .brand { min-height: auto; padding: 30px; }
      .panel { padding: 30px; }
      .row { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <main class="shell">
    <section class="layout">
      <aside class="brand">
        <div>
          <div class="badge">W-H 真实账号链路演示</div>
          <h1 id="brandTitle">账号登录系统</h1>
          <p>
            这是临时前端，但按真实用户流程拆成多个页面：
            注册、登录、忘记密码、重置密码、工作台首页、修改密码。
            页面调用工作台后端，再由后端调用远端账号服务。
          </p>
          <div class="steps">
            <div class="step"><b>1</b><span>注册成功后跳转登录页</span></div>
            <div class="step"><b>2</b><span>登录成功后跳转工作台首页</span></div>
            <div class="step"><b>3</b><span>忘记密码生成一次性凭证，再跳转重置密码页</span></div>
            <div class="step"><b>4</b><span>修改或重置密码后清空登录态，需要重新登录</span></div>
          </div>
        </div>
        <p>API 前缀：<code id="apiLabel"></code></p>
      </aside>

      <section class="panel">
        <div id="viewLogin">
          <h2>登录</h2>
          <p>输入账号密码，成功后进入工作台首页。</p>
          <label>用户名 / 邮箱</label>
          <input id="loginIdentifier" autocomplete="username" />
          <label>密码</label>
          <input id="loginPassword" type="password" autocomplete="current-password" />
          <div class="actions">
            <button onclick="login()">登录</button>
            <a id="toRegister">没有账号？注册</a>
            <a id="toForgot">忘记密码？</a>
          </div>
        </div>

        <div id="viewRegister" class="hidden">
          <h2>注册账号</h2>
          <p>创建账号后自动跳回登录页。</p>
          <div class="row">
            <div><label>用户名</label><input id="regUsername" autocomplete="username" /></div>
            <div><label>邮箱</label><input id="regEmail" autocomplete="email" /></div>
          </div>
          <label>密码</label>
          <input id="regPassword" type="password" autocomplete="new-password" />
          <label>角色</label>
          <select id="regRole"><option value="operator">operator（普通用户，默认）</option></select>
          <div class="actions">
            <button onclick="registerAccount()">注册</button>
            <a id="toLoginFromRegister">已有账号？去登录</a>
          </div>
        </div>

        <div id="viewForgot" class="hidden">
          <h2>忘记密码</h2>
          <p>开发演示阶段会直接返回 reset token；正式阶段这里应改为发送邮箱链接。</p>
          <label>用户名 / 邮箱</label>
          <input id="forgotIdentifier" autocomplete="username" />
          <div class="actions">
            <button onclick="forgotPassword()">获取重置凭证</button>
            <a id="toLoginFromForgot">想起来了？去登录</a>
          </div>
        </div>

        <div id="viewReset" class="hidden">
          <h2>重置密码</h2>
          <p>使用一次性 reset token 设置新密码。成功后跳回登录页。</p>
          <label>Reset Token</label>
          <input id="resetToken" />
          <label>新密码</label>
          <input id="resetNewPassword" type="password" autocomplete="new-password" />
          <div class="actions">
            <button onclick="resetPassword()">重置密码</button>
            <a id="toLoginFromReset">返回登录</a>
          </div>
        </div>

        <div id="viewDashboard" class="hidden">
          <div class="topline">
            <div>
              <h2>工作台首页</h2>
              <p>这里模拟登录后进入系统。后续可接左侧栏各业务模块。</p>
            </div>
            <button class="danger" onclick="logout()">退出</button>
          </div>
          <div class="kv">
            <div><strong>本地 token</strong><span id="dashLocalToken">-</span></div>
            <div><strong>远端 token</strong><span id="dashRemoteToken">-</span></div>
            <div><strong>用户</strong><span id="dashUser">-</span></div>
            <div><strong>角色</strong><span id="dashRole">-</span></div>
            <div><strong>工作区</strong><span id="dashWorkspace">-</span></div>
          </div>
          <div class="actions">
            <button onclick="me()">刷新登录态</button>
            <button class="secondary" onclick="go('/dev/auth/change-password')">修改密码</button>
          </div>
        </div>

        <div id="viewChange" class="hidden">
          <h2>修改密码</h2>
          <p>已登录用户知道旧密码时修改密码。成功后退出登录并返回登录页。</p>
          <label>用户名 / 邮箱</label>
          <input id="changeIdentifier" autocomplete="username" readonly />
          <label>当前密码</label>
          <input id="changeOldPassword" type="password" autocomplete="current-password" />
          <label>新密码</label>
          <input id="changeNewPassword" type="password" autocomplete="new-password" />
          <div class="actions">
            <button onclick="changePassword()">确认修改</button>
            <button class="secondary" onclick="go('/dev/auth/dashboard')">返回首页</button>
          </div>
        </div>

        <div id="status" class="status">等待操作。</div>
        <pre id="output">{}</pre>
      </section>
    </section>
  </main>

  <script>
    const apiBase = (new URLSearchParams(location.search).get("api") || "").replace(/\\/$/, "");
    const apiQuery = apiBase ? "?api=" + encodeURIComponent(apiBase) : "";
    let localToken = sessionStorage.getItem("wh_demo_token") || "";
    let account = JSON.parse(sessionStorage.getItem("wh_demo_account") || "{}");

    document.getElementById("apiLabel").textContent = apiBase || "同源 /api/customer";

    function maskToken(value) {
      if (!value) return "";
      return value.slice(0, 9) + "***" + value.slice(-6);
    }

    function go(path) {
      history.pushState({}, "", path + apiQuery);
      render();
    }

    function replaceTo(path) {
      history.replaceState({}, "", path + apiQuery);
      render();
    }

    function setFlash(message, type = "") {
      sessionStorage.setItem("wh_demo_flash", JSON.stringify({message, type}));
    }

    function resetFeedback() {
      const el = document.getElementById("status");
      el.className = "status";
      el.textContent = "等待操作。";
      document.getElementById("output").textContent = "{}";
    }

    function consumeFlash() {
      const raw = sessionStorage.getItem("wh_demo_flash");
      if (!raw) return false;
      sessionStorage.removeItem("wh_demo_flash");
      try {
        const data = JSON.parse(raw);
        setStatus(data.message || "", data.type || "");
        return true;
      } catch (_) {
        return false;
      }
    }

    function setStatus(message, type = "") {
      const el = document.getElementById("status");
      el.className = "status " + type;
      el.textContent = message;
    }

    function showOutput(method, path, status, body) {
      const safe = JSON.parse(JSON.stringify(body || {}));
      if (safe.token) safe.token = maskToken(safe.token);
      if (safe.reset_token) safe.reset_token = maskToken(safe.reset_token);
      if (safe.raw && safe.raw.reset_token) safe.raw.reset_token = maskToken(safe.raw.reset_token);
      if (safe.raw && safe.raw.raw && safe.raw.raw.reset_token) safe.raw.raw.reset_token = maskToken(safe.raw.raw.reset_token);
      if (safe.account && safe.account.remote_token) safe.account.remote_token = maskToken(safe.account.remote_token);
      if (safe.account && safe.account.raw && safe.account.raw.token) safe.account.raw.token = maskToken(safe.account.raw.token);
      document.getElementById("output").textContent = method + " " + path + "\\nHTTP " + status + "\\n\\n" + JSON.stringify(safe, null, 2);
    }

    async function request(method, path, body) {
      const headers = {"Content-Type": "application/json"};
      if (localToken) headers.Authorization = "Bearer " + localToken;
      const url = apiBase + path;
      const response = await fetch(url, {method, headers, body: body ? JSON.stringify(body) : undefined});
      let data = {};
      try { data = await response.json(); } catch (_) { data = {detail: await response.text()}; }
      showOutput(method, url, response.status, data);
      if (!response.ok) throw new Error(data.detail || data.message || "请求失败");
      return data;
    }

    function saveSession(data) {
      localToken = data.token || "";
      account = data.account || {};
      sessionStorage.setItem("wh_demo_token", localToken);
      sessionStorage.setItem("wh_demo_account", JSON.stringify(account));
    }

    function clearSession() {
      localToken = "";
      account = {};
      sessionStorage.removeItem("wh_demo_token");
      sessionStorage.removeItem("wh_demo_account");
    }

    function fillDashboard() {
      const remoteToken = account.remote_token || (account.raw && account.raw.token) || "";
      document.getElementById("dashLocalToken").textContent = localToken ? maskToken(localToken) : "-";
      document.getElementById("dashRemoteToken").textContent = remoteToken ? maskToken(remoteToken) : "-";
      document.getElementById("dashUser").textContent = account.username || "-";
      document.getElementById("dashRole").textContent = account.role || "-";
      document.getElementById("dashWorkspace").textContent = account.workspace_code || "-";
    }

    function render() {
      resetFeedback();
      const path = location.pathname;
      const views = ["viewLogin", "viewRegister", "viewForgot", "viewReset", "viewDashboard", "viewChange"];
      views.forEach(id => document.getElementById(id).classList.add("hidden"));
      const map = {
        "/dev/auth/register": "viewRegister",
        "/dev/auth/forgot-password": "viewForgot",
        "/dev/auth/reset-password": "viewReset",
        "/dev/auth/dashboard": "viewDashboard",
        "/dev/auth/change-password": "viewChange",
      };
      let view = map[path] || "viewLogin";
      if ((view === "viewDashboard" || view === "viewChange") && !localToken) {
        setFlash("请先登录后再访问该页面。", "err");
        history.replaceState({}, "", "/dev/auth/login" + apiQuery);
        view = "viewLogin";
      }
      document.getElementById(view).classList.remove("hidden");
      document.getElementById("brandTitle").textContent = {
        viewLogin: "欢迎回来",
        viewRegister: "创建账号",
        viewForgot: "找回密码",
        viewReset: "设置新密码",
        viewDashboard: "进入工作台",
        viewChange: "账号安全",
      }[view];
      if (view === "viewDashboard") fillDashboard();
      if (view === "viewChange") {
        document.getElementById("changeIdentifier").value = account.username || account.email || "";
      }
      if (view === "viewReset") {
        document.getElementById("resetToken").value = sessionStorage.getItem("wh_demo_reset_token") || document.getElementById("resetToken").value;
      }
      consumeFlash();
    }

    async function registerAccount() {
      try {
        const username = document.getElementById("regUsername").value.trim();
        const email = document.getElementById("regEmail").value.trim();
        const password = document.getElementById("regPassword").value;
        const role = document.getElementById("regRole").value;
        if (!username || !password) throw new Error("请输入用户名和密码");
        await request("POST", "/api/customer/register", {
          username, email, password, role,
          workspace_code: "wh_demo",
          workspace_name: "真实服务器演示工作区"
        });
        setFlash("注册成功，已跳转到登录页。", "ok");
        document.getElementById("loginIdentifier").value = username;
        go("/dev/auth/login");
      } catch (err) {
        setStatus("注册失败：" + err.message, "err");
      }
    }

    async function login() {
      try {
        const identifier = document.getElementById("loginIdentifier").value.trim();
        const password = document.getElementById("loginPassword").value;
        if (!identifier || !password) throw new Error("请输入账号和密码");
        const payload = identifier.includes("@") ? {email: identifier, password} : {username: identifier, password};
        const data = await request("POST", "/api/customer/login", payload);
        saveSession(data);
        setFlash("登录成功，已进入工作台首页。", "ok");
        go("/dev/auth/dashboard");
      } catch (err) {
        setStatus("登录失败：" + err.message, "err");
      }
    }

    async function forgotPassword() {
      try {
        const identifier = document.getElementById("forgotIdentifier").value.trim();
        if (!identifier) throw new Error("请输入账号或邮箱");
        const payload = identifier.includes("@") ? {email: identifier} : {username: identifier};
        const data = await request("POST", "/api/customer/forgot-password", payload);
        const resetToken = data.raw && data.raw.raw && data.raw.raw.reset_token || data.raw && data.raw.reset_token || "";
        if (resetToken) {
          sessionStorage.setItem("wh_demo_reset_token", resetToken);
          document.getElementById("resetToken").value = resetToken;
          setFlash("已生成一次性 reset token，跳转到重置密码页。正式阶段应改为邮件链接。", "ok");
        } else {
          setFlash("如果账号存在，系统已生成重置凭证。", "ok");
        }
        go("/dev/auth/reset-password");
      } catch (err) {
        setStatus("忘记密码失败：" + err.message, "err");
      }
    }

    async function resetPassword() {
      try {
        const resetToken = document.getElementById("resetToken").value.trim();
        const newPassword = document.getElementById("resetNewPassword").value;
        if (!resetToken || !newPassword) throw new Error("请输入 reset token 和新密码");
        await request("POST", "/api/customer/reset-password", {reset_token: resetToken, new_password: newPassword});
        clearSession();
        sessionStorage.removeItem("wh_demo_reset_token");
        setFlash("密码重置成功，已跳转登录页，请用新密码登录。", "ok");
        go("/dev/auth/login");
      } catch (err) {
        setStatus("重置密码失败：" + err.message, "err");
      }
    }

    async function changePassword() {
      try {
        if (!localToken) throw new Error("请先登录");
        const identifier = account.username || account.email || document.getElementById("changeIdentifier").value.trim();
        const currentPassword = document.getElementById("changeOldPassword").value;
        const newPassword = document.getElementById("changeNewPassword").value;
        if (!identifier || !currentPassword || !newPassword) throw new Error("请输入当前密码和新密码");
        const payload = identifier.includes("@")
          ? {email: identifier, current_password: currentPassword, new_password: newPassword}
          : {username: identifier, current_password: currentPassword, new_password: newPassword};
        await request("POST", "/api/customer/change-password", payload);
        clearSession();
        setFlash("修改密码成功，旧登录态已失效，请重新登录。", "ok");
        go("/dev/auth/login");
      } catch (err) {
        setStatus("修改密码失败：" + err.message, "err");
      }
    }

    async function me() {
      try {
        if (!localToken) throw new Error("请先登录");
        const data = await request("GET", "/api/customer/me");
        setStatus("登录态有效。", "ok");
        if (data.username) account = {...account, ...data};
        fillDashboard();
      } catch (err) {
        setStatus("登录态验证失败：" + err.message, "err");
      }
    }

    async function logout() {
      try {
        if (localToken) await request("POST", "/api/customer/logout");
      } catch (_) {
      } finally {
        clearSession();
        setFlash("已退出登录，跳转回登录页。", "ok");
        go("/dev/auth/login");
      }
    }

    document.getElementById("toRegister").onclick = () => go("/dev/auth/register");
    document.getElementById("toForgot").onclick = () => go("/dev/auth/forgot-password");
    document.getElementById("toLoginFromRegister").onclick = () => go("/dev/auth/login");
    document.getElementById("toLoginFromForgot").onclick = () => go("/dev/auth/login");
    document.getElementById("toLoginFromReset").onclick = () => go("/dev/auth/login");
    window.onpopstate = render;

    const savedReset = sessionStorage.getItem("wh_demo_reset_token") || "";
    if (savedReset) document.getElementById("resetToken").value = savedReset;
    if (account.username) {
      document.getElementById("changeIdentifier").value = account.username;
      document.getElementById("loginIdentifier").value = account.username;
    }
    render();
  </script>
</body>
</html>
"""
