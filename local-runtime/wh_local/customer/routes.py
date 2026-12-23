from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

# 模块级 import：FastAPI 依赖注入必须能按**模块全局**解析这个注解名。本模块启用了
# ``from __future__ import annotations``，注解是字符串；若写成函数内 import，
# FastAPI 解析不到 BackgroundTasks（会当普通参数 → 钩子永不触发，且 /openapi.json 报
# PydanticUserError）。其余 fastapi 符号仍保持函数内惰性 import。
from fastapi import BackgroundTasks

from ..config import APP_VERSION
from ..runtime_logs import business_logger
from .contracts import (
    CustomerAuthPermissionError,
    CustomerAuthRejected,
    CustomerAuthUnavailable,
)
from .local_session import LocalSessionService
from .remote_client import CustomerAuthClient


_AUTHORIZATION_VALUE = re.compile(
    r"(?i)(\bauthorization\b\s*[:=]\s*)((?:bearer\s+)?[^\s,;]+)"
)
_CREDENTIAL_VALUE = re.compile(
    r"(?i)(\b(?:remote[\s._-]*token|access[\s._-]*token|session[\s._-]*token|"
    r"ark[\s._-]*api[\s._-]*key|wuyin[\s._-]*api[\s._-]*key|api[\s._-]*key|token)"
    r"\b\s*[:=]\s*)[^\s,;]+"
)
_BEARER_VALUE = re.compile(r"(?i)\bbearer\s+[^\s,;]+")

# ── 隐私政策文档（服务端托管，公开只读） ──────────────────────────────
# 前端只和本地后端打交道：本地转发平台服务器的 /privacy.json，并做 5 分钟缓存，
# 断网或远端故障时把上一次成功的内容原样返回（stale），前端据此回退内置常量。
_PRIVACY_POLICY_URL = (
    os.environ.get("WH_LOCAL_PRIVACY_POLICY_URL", "").strip()
    or "https://workbench.haocoming.top/privacy.json"
)
_PRIVACY_POLICY_TTL_SECONDS = 300.0
_PRIVACY_POLICY_TIMEOUT_SECONDS = 5.0
_privacy_policy_cache: dict[str, Any] = {"at": 0.0, "document": None}
_privacy_policy_lock = threading.Lock()


def _fetch_privacy_policy_document() -> dict[str, Any] | None:
    """拉一次远端隐私政策文档；任何失败都返回 None（由调用方决定是否用旧缓存）。"""
    try:
        import requests

        response = requests.get(
            _PRIVACY_POLICY_URL,
            timeout=_PRIVACY_POLICY_TIMEOUT_SECONDS,
            headers={"Accept": "application/json"},
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except Exception:  # noqa: BLE001 - 网络/解析失败一律按「没有远端文档」处理
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("published") is False:
        return None
    return payload


def _public_account(customer: Any) -> dict[str, Any]:
    """Serialize only fields that belong to the local customer API contract."""
    return {
        "customer_id": customer.customer_id,
        "username": customer.username,
        "email": customer.email,
        "account_status": customer.account_status,
        "login_status": customer.login_status,
        "role": customer.role,
        "workspace_code": customer.workspace_code,
        "workspace_name": customer.workspace_name,
        # 平台下发的 POD 协议确认状态：前端据此决定是否还需要强制弹窗。
        "pod_agreement_confirmed": bool(
            getattr(customer, "pod_agreement_confirmed", False)
        ),
    }


def _public_action(result: Any) -> dict[str, Any]:
    """Do not forward an upstream action's arbitrary ``raw`` envelope."""
    return {"ok": bool(result.ok), "message": str(result.message)}


def _safe_error_detail(value: object) -> str:
    detail = str(value).strip()[:300]
    detail = _AUTHORIZATION_VALUE.sub(
        lambda match: (
            f"{match.group(1)}Bearer [redacted]"
            if match.group(2).lower().startswith("bearer ")
            else f"{match.group(1)}[redacted]"
        ),
        detail,
    )
    detail = _BEARER_VALUE.sub("Bearer [redacted]", detail)
    return _CREDENTIAL_VALUE.sub(lambda match: f"{match.group(1)}[redacted]", detail)


def _public_station_application(payload: dict[str, Any]) -> dict[str, Any]:
    """分站申请的客户端视图：只透出状态相关字段，绝不回分站密码。

    分站专属账号密码由后台以定向公告下发，用户从站内信里查看；这里回传密码
    会让免登录申请接口变成撞库口令的泄露面。
    """
    application = payload.get("application") if isinstance(payload.get("application"), dict) else {}
    return {
        "ok": bool(payload.get("ok", True)),
        "duplicated": bool(payload.get("duplicated")),
        "message": str(payload.get("message") or ""),
        "application": (
            {
                "status": str(application.get("status") or "pending"),
                "applied_at": str(application.get("applied_at") or ""),
                "decided_at": str(application.get("decided_at") or ""),
                "reject_reason": str(application.get("reject_reason") or ""),
                "station_username": str(application.get("station_username") or ""),
                "login_url": str(application.get("login_url") or ""),
            }
            if application
            else None
        ),
    }


def create_customer_router(
    remote_auth: CustomerAuthClient,
    sessions: LocalSessionService,
    *,
    on_login_success: Callable[[], None] | None = None,
):
    """Create FastAPI routes for customer account access.

    The import is intentionally inside the function so the module can still be
    imported in tests or tooling before FastAPI dependencies are installed.

    ``on_login_success`` 在**登录成功、且远端 token 已就绪之后**用 BackgroundTasks
    触发（响应发出后再跑，不拖慢登录）。POD 日志每日上传依赖它——远端 token 只存在
    进程内存，启动那一刻必然还没有，只能等登录后。
    """

    from fastapi import APIRouter, BackgroundTasks, Header, HTTPException

    router = APIRouter(prefix="/api/customer", tags=["customer-auth"])

    def handle_auth_error(exc: Exception):
        if isinstance(exc, CustomerAuthUnavailable):
            raise HTTPException(status_code=503, detail=_safe_error_detail(exc))
        if isinstance(exc, CustomerAuthRejected):
            raise HTTPException(status_code=exc.status_code, detail=_safe_error_detail(exc.message))
        if isinstance(exc, CustomerAuthPermissionError):
            # 必须排在 `isinstance(exc, PermissionError)` 之前：本类继承
            # PermissionError，否则永远落进兜底 403 分支，上游的 401 被丢掉。
            # 会话失效（被顶替/过期）的契约是 401 + detail 含 "session revoked"，
            # 前端 client.ts:90-99 硬性要求 status === 401 才判为会话失效并回
            # 登录页；回成 403 只会让用户看到「操作失败」而卡在坏掉的登录态。
            raise HTTPException(status_code=exc.status_code, detail=_safe_error_detail(exc))
        if isinstance(exc, PermissionError):
            raise HTTPException(status_code=403, detail=_safe_error_detail(exc))
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=_safe_error_detail(exc))
        raise exc

    def bearer_token(authorization: str | None) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")
        return authorization.removeprefix("Bearer ").strip()

    @router.post("/login")
    def login(payload: dict[str, Any], background: BackgroundTasks) -> dict[str, Any]:
        try:
            customer = remote_auth.login(payload)
            session = sessions.login_customer(customer)
            if on_login_success is not None:
                # 登录成功后才可能有远端 token；交给 BackgroundTasks 在响应之后执行，
                # 既不拖慢登录，也不引入常驻线程。
                # 注意：注解必须就是 BackgroundTasks，不能写成 ``BackgroundTasks | None``——
                # 后者会让 FastAPI 不再把它当依赖注入，普通参数默认 None，钩子永不触发，
                # 还会让 /openapi.json 生成报 PydanticUserError。
                background.add_task(on_login_success)
            return {
                "ok": True,
                "user_id": session.user_id,
                "token": session.token,
                "expires_at": session.expires_at,
                "account": {
                    **_public_account(customer),
                    # 前端用 workspace_id 做业务数据隔离键（X-Workspace-ID）。
                    "workspace_id": session.workspace_id,
                },
            }
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/register")
    def register(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.register(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/activate")
    def activate(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.activate(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/email-code")
    def email_code(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.email_code(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/password-reset")
    def password_reset(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.password_reset(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/change-password")
    def change_password(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.change_password(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/change-username")
    def change_username(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "change_username"):
                raise CustomerAuthUnavailable("remote account service is not configured")
            return _public_action(remote_auth.change_username(payload, remote_token_from_local_session(authorization)))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/forgot-password")
    def forgot_password(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.forgot_password(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/reset-password")
    def reset_password(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return _public_action(remote_auth.reset_password(payload))
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/me")
    def me(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            return sessions.me(bearer_token(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    def local_session_from_token(authorization: str | None):
        token = bearer_token(authorization)
        session = sessions.store.get_session(token)
        if session is None:
            raise CustomerAuthRejected(401, "login session expired, please sign in again")
        return session

    def remote_token_from_local_session(authorization: str | None) -> str:
        session = local_session_from_token(authorization)
        if not session.remote_token:
            # 本地会话仍在但远程会话缺失（应用重启或远程 token 失效）：
            # 按登录失效处理，引导用户重新登录。
            raise CustomerAuthRejected(401, "remote customer session is missing, please sign in again")
        return session.remote_token

    @router.get("/privacy-policy")
    def get_privacy_policy() -> dict[str, Any]:
        """转发平台服务器托管的隐私政策文档（公开只读，本地缓存 5 分钟）。

        返回 ``{"ok": bool, "document": {...}|None, "cached": bool}``。
        失败时 ``ok=false`` 且 ``document`` 可能是上一次成功的旧文档：
        前端拿不到新版就用旧版/内置常量，绝不阻塞登录。
        """
        with _privacy_policy_lock:
            cached = _privacy_policy_cache["document"]
            fresh = cached is not None and (
                time.monotonic() - _privacy_policy_cache["at"] < _PRIVACY_POLICY_TTL_SECONDS
            )
        if fresh:
            return {"ok": True, "document": cached, "cached": True}
        document = _fetch_privacy_policy_document()
        if document is None:
            with _privacy_policy_lock:
                stale = _privacy_policy_cache["document"]
            return {"ok": stale is not None, "document": stale, "cached": stale is not None}
        with _privacy_policy_lock:
            _privacy_policy_cache["at"] = time.monotonic()
            _privacy_policy_cache["document"] = document
        return {"ok": True, "document": document, "cached": False}

    @router.post("/pod-agreement")
    def submit_pod_agreement(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """把「用户是否确认 POD 使用协议」直接转发平台服务器（本地不落库）。

        前端只提交 ``agreed``；``username`` 从本地会话取，不信任前端上报。
        远端未配置或上报失败时返回 ``reported=false``，不阻塞前端关闭弹窗。
        """
        try:
            session = local_session_from_token(authorization)
            agreed = payload.get("agreed")
            if not isinstance(agreed, bool):
                raise CustomerAuthRejected(400, "agreed must be a boolean")
            if not session.remote_token or not hasattr(
                remote_auth, "submit_pod_agreement"
            ):
                return {"ok": True, "reported": False}
            try:
                remote_auth.submit_pod_agreement(
                    session.remote_token,
                    {"username": session.username, "agreed": agreed},
                )
            except Exception:
                # 协议确认是附加统计：远端失败不回错误码，避免把用户顶回登录页。
                return {"ok": True, "reported": False}
            return {"ok": True, "reported": True}
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/billing/summary")
    def billing_summary(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "billing_summary"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.billing_summary(remote_token_from_local_session(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/billing/usage")
    def billing_usage_history(
        cursor: str = "",
        limit: int = 30,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "billing_usage_history"):
                raise CustomerAuthUnavailable("remote billing history is not configured")
            return remote_auth.billing_usage_history(
                remote_token_from_local_session(authorization),
                cursor=cursor,
                limit=limit,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/billing/ledger")
    def billing_point_ledger(
        category: str = "",
        limit: int = 20,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "billing_ledger_history"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.billing_ledger_history(
                remote_token_from_local_session(authorization),
                category=category,
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/topup-orders")
    def create_topup_order(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "create_topup_order"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.create_topup_order(
                remote_token_from_local_session(authorization),
                payload,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/topup-quote")
    def quote_topup(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "quote_topup"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.quote_topup(
                remote_token_from_local_session(authorization),
                payload,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/billing/station-binding")
    def get_billing_station_binding(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "get_station_binding"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.get_station_binding(remote_token_from_local_session(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/station-binding")
    def confirm_billing_station_binding(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "confirm_station_binding"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.confirm_station_binding(
                remote_token_from_local_session(authorization),
                payload,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/plan-basic/claim")
    def claim_basic_weekly(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """基础版每周直接领取 1000 积分；真正的钱包写入在远端 customer-auth 服务。"""
        try:
            if not hasattr(remote_auth, "claim_basic_weekly"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.claim_basic_weekly(remote_token_from_local_session(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/plan-enterprise/claim")
    def claim_enterprise_weekly(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """企业版每周直接领取 1000 积分；真正的钱包写入在远端 customer-auth 服务。"""
        try:
            if not hasattr(remote_auth, "claim_enterprise_weekly"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.claim_enterprise_weekly(remote_token_from_local_session(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/invitations/redeem")
    def redeem_invitation(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """客户自助兑换邀请码：按码面额发放永久积分；真正的钱包写入在远端 customer-auth 服务。"""
        try:
            if not hasattr(remote_auth, "redeem_invitation"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.redeem_invitation(
                remote_token_from_local_session(authorization),
                payload,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/billing/daily-extra/claim")
    def claim_daily_extra(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """每日签到：首签 500 永久 + 日常 100 限时；真正的钱包写入在远端 customer-auth 服务。"""
        try:
            if not hasattr(remote_auth, "claim_daily_extra"):
                raise CustomerAuthUnavailable("remote billing service is not configured")
            return remote_auth.claim_daily_extra(remote_token_from_local_session(authorization))
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/logout")
    def logout(authorization: str | None = Header(default=None)) -> dict[str, bool]:
        try:
            token = bearer_token(authorization)
            # 登出时联动撤销云端登录态（单端登录），失败不阻断本地登出。
            try:
                session = sessions.store.get_session(token)
                remote_token = session.remote_token if session is not None else ""
                if remote_token:
                    remote_auth.logout(remote_token)
            except Exception:
                pass
            sessions.logout(token)
            try:
                business_logger("login").info(
                    "登出 | token=%s | workspace=%s",
                    (token[:8] + "…") if token else "-",
                    getattr(sessions.store, "workspace_id", "")
                    if hasattr(sessions.store, "workspace_id") else "-")
            except Exception:  # noqa: BLE001 登出日志失败不阻断
                pass
            return {"ok": True}
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/feedback")
    def submit_feedback(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "submit_feedback"):
                raise CustomerAuthUnavailable("remote feedback service is not configured")
            # 版本与平台由本地后端注入（本地知道自己的编译版本），不信任前端上报。
            enriched = dict(payload)
            enriched.setdefault("app_version", APP_VERSION)
            enriched.setdefault(
                "platform",
                "windows" if sys.platform == "win32" else "macos" if sys.platform == "darwin" else "linux",
            )
            return remote_auth.submit_feedback(remote_token_from_local_session(authorization), enriched)
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/feedback/mine")
    def my_feedback(
        limit: int = 20,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if not hasattr(remote_auth, "list_my_feedback"):
                raise CustomerAuthUnavailable("remote feedback service is not configured")
            return remote_auth.list_my_feedback(
                remote_token_from_local_session(authorization),
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/assets")
    def list_assets(
        limit: int = 48,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """手机互通资产列表（云端账号维度代理，返回元数据不含原图数据）。"""
        try:
            if not hasattr(remote_auth, "list_mobile_assets"):
                raise CustomerAuthUnavailable("remote asset service is not configured")
            return remote_auth.list_mobile_assets(
                remote_token_from_local_session(authorization),
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/assets/{asset_id}")
    def get_asset(asset_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """单个资产详情（含 base64 原数据），供 PC 端预览 / 下载 / 送入业务。"""
        try:
            if not hasattr(remote_auth, "get_mobile_asset"):
                raise CustomerAuthUnavailable("remote asset service is not configured")
            return remote_auth.get_mobile_asset(
                remote_token_from_local_session(authorization),
                asset_id,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.delete("/assets/{asset_id}")
    def delete_asset(asset_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """删除本人账号下的单个资产。"""
        try:
            if not hasattr(remote_auth, "delete_mobile_asset"):
                raise CustomerAuthUnavailable("remote asset service is not configured")
            return remote_auth.delete_mobile_asset(
                remote_token_from_local_session(authorization),
                asset_id,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/captures")
    def list_captures(
        status: str = "",
        limit: int = 100,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """手机端采集链接列表（云端账号维度代理，PC「手机端导入」面板用）。"""
        try:
            if not hasattr(remote_auth, "list_mobile_captures"):
                raise CustomerAuthUnavailable("remote capture service is not configured")
            return remote_auth.list_mobile_captures(
                remote_token_from_local_session(authorization),
                status=status,
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/captures/{capture_id}/imported")
    def mark_capture_imported(
        capture_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """PC 端导入成功后回执：把该条手机采集链接标记为已导入。"""
        try:
            if not hasattr(remote_auth, "mark_mobile_capture_imported"):
                raise CustomerAuthUnavailable("remote capture service is not configured")
            return remote_auth.mark_mobile_capture_imported(
                remote_token_from_local_session(authorization),
                capture_id,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.delete("/captures/{capture_id}")
    def delete_capture(
        capture_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """删除本人账号下的单条手机采集链接。"""
        try:
            if not hasattr(remote_auth, "delete_mobile_capture"):
                raise CustomerAuthUnavailable("remote capture service is not configured")
            return remote_auth.delete_mobile_capture(
                remote_token_from_local_session(authorization),
                capture_id,
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.post("/station-application")
    def submit_station_application(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """提交分站申请（个人中心「推广计划 · 申请加入」）。

        account_id 与用户名取自本地登录会话，前端只能补充联系方式与申请说明；
        提交后由后台在 1~3 个工作日内答复，批准时把分站专属账号密码以定向公告下发。
        """
        try:
            if not hasattr(remote_auth, "submit_station_application"):
                raise CustomerAuthUnavailable("station application service is not configured")
            remote_token = remote_token_from_local_session(authorization)
            session = local_session_from_token(authorization)
            # 远端会话令牌是发布后台认身份的唯一依据（账号 ID 可由邮箱哈希推导，
            # 不能当身份）；缺失时 remote_token_from_local_session 会按登录失效处理。
            return _public_station_application(
                remote_auth.submit_station_application(
                    {
                        "account_id": session.user_id,
                        "username": session.username,
                        "email": str(payload.get("email") or ""),
                        "contact": str(payload.get("contact") or ""),
                        "note": str(payload.get("note") or ""),
                    },
                    remote_token=remote_token,
                )
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/station-application")
    def my_station_application(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """查询本账号最近一条分站申请的状态（审核中 / 已成立分站 / 已驳回 / 已撤销）。"""
        try:
            if not hasattr(remote_auth, "get_station_application"):
                raise CustomerAuthUnavailable("station application service is not configured")
            session = local_session_from_token(authorization)
            return _public_station_application(
                remote_auth.get_station_application(
                    session.user_id,
                    remote_token=remote_token_from_local_session(authorization),
                )
            )
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/station-partners")
    def list_station_partners(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """合作中的中转站清单（编号 + 名称），充值页「中转编号」下拉框用。"""
        try:
            if not hasattr(remote_auth, "list_partner_stations"):
                raise CustomerAuthUnavailable("station application service is not configured")
            local_session_from_token(authorization)
            return remote_auth.list_partner_stations()
        except Exception as exc:
            handle_auth_error(exc)

    @router.get("/station-partners/{station_code}")
    def station_partner_tiers(
        station_code: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """按中转编号取该站在其网站上配置的充值档位（最多 6 档）。"""
        try:
            if not hasattr(remote_auth, "get_partner_tiers"):
                raise CustomerAuthUnavailable("station application service is not configured")
            local_session_from_token(authorization)
            return remote_auth.get_partner_tiers(station_code)
        except Exception as exc:
            handle_auth_error(exc)

    return router
