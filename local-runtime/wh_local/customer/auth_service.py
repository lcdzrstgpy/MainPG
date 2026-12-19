from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
from typing import Any

from ..billing import _activate_plan, _ensure_wallet, grant_points_to_wallet
from ..db import transaction
from ..runtime_logs import business_logger
from .contracts import CustomerAuthActionResult, CustomerAuthResult, CustomerAuthUnavailable
from .email_sender import EmailDeliveryError, VerificationEmailSender


DEFAULT_ITERATIONS = 200_000
DEFAULT_WORKSPACE_ID = "default"
DEFAULT_WORKSPACE_CODE = "local-demo"
FEEDBACK_RETENTION_DAYS = 14
FEEDBACK_PURGE_BATCH = 500
PASSWORD_RESET_TTL = timedelta(minutes=30)
EMAIL_CODE_TTL = timedelta(minutes=10)
EMAIL_CODE_RESEND_SECONDS = 60
EMAIL_CODE_EMAIL_HOURLY_LIMIT = 5
EMAIL_CODE_IP_HOURLY_LIMIT = 20
EMAIL_CODE_MAX_ATTEMPTS = 5
DEFAULT_WORKSPACE_NAME = "本地演示工作区"
# 会话失联阈值：超过该阈值未刷新 last_used_at 才视为「已关闭页面/断线」，
# 此时允许该账号在同类设备重新登录，并撤销此前的旧会话。
#
# 2026-10-14：300s → 3600s（60 分钟）。原因：远端（服务器）只会在「查远端库」的
# 鉴权路径写 last_used_at，而客户端日常请求（/api/customer/me、任务数轮询、维度
# 通知）走的是本地会话、根本不触达远端 —— 用户人在电脑前正常使用，也可能因为
# 几十分钟没触发远端调用而被判「失联」，于是任何一次同类设备登录都会**静默撤销**
# 当前会话，表现为"登录态过一会儿就掉"。放宽到 60 分钟后，正常使用期间不会被误判；
# 客户端确实关闭超过 60 分钟，仍可自然重新登录，不必走「强制登录」。
SESSION_STALE_SECONDS = 3600

# 是否限制「同一 client_type 只允许一个活跃会话」。
#
# 2026-10-22 起默认关闭。原来开着时，第二个端登录会把第一个端的会话撤销掉，两端
# 互相顶：线上统计 10-21 单账号一天 26 次强制登录、18 组「同一秒两条登录记录」，
# 用户看到的就是「登录态老是掉」。上面的 300s→3600s 只是把误判窗口拉长，没解决
# 互踢本身。
#
# 关闭后每个端各拿各的 token，互不影响；计费按 account 走，不按 session 计数。
# 要退回旧行为：环境变量 WH_SINGLE_SESSION_PER_CLIENT_TYPE=1 并重启服务。
ALLOW_MULTI_SESSION = (
    (os.environ.get("WH_SINGLE_SESSION_PER_CLIENT_TYPE") or "0").strip().lower()
    not in {"1", "true", "yes", "on"}
)

# 客户端类型：单端登录互踢按该维度分组，手机端与 PC 端互不顶替。
CLIENT_TYPE_PC = "pc"
CLIENT_TYPE_MOBILE = "mobile"
_MOBILE_CLIENT_ALIASES = {"mobile", "app", "android", "ios", "phone", "companion"}

# 登录防爆破：15 分钟内同账号连续失败 5 次即锁定，之后登录直接拒绝。
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_WINDOW_SECONDS = 15 * 60


class SQLiteCustomerAuthService:
    """Local SQLite customer-account service.

    This service is the phase-2 replacement for the temporary mock auth server.
    It keeps the external /api/customer/* route contract stable while storing
    real accounts and password credentials in the shared SQLite database.
    """

    def __init__(
        self,
        database_path: Path,
        *,
        email_sender: VerificationEmailSender | None = None,
        email_code_secret: str = "",
    ):
        self.database_path = database_path
        self.email_sender = email_sender
        self.email_code_secret = str(email_code_secret or "")

    def login(self, payload: dict[str, Any]) -> CustomerAuthResult:
        identifier = _text(payload, "username") or _text(payload, "email")
        password = _text(payload, "password")
        # 强制登录：账号已有活跃会话时，用户明确选择"退出其他设备"后撤销旧会话放行。
        force = bool(payload.get("force") or payload.get("force_relogin"))
        if not identifier or not password:
            self._log_login("", identifier, "", False, "missing username/email or password")
            raise ValueError("username/email and password are required")

        with transaction(self.database_path) as conn:
            row = conn.execute(
                """
                SELECT
                    a.account_id,
                    a.username,
                    a.email,
                    a.display_name,
                    a.role,
                    a.workspace_id,
                    a.account_status,
                    w.workspace_code,
                    w.workspace_name,
                    c.password_hash,
                    c.salt,
                    c.algorithm,
                    c.iterations
                FROM auth_accounts a
                JOIN auth_password_credentials c ON c.account_id = a.account_id
                LEFT JOIN workspaces w ON w.workspace_id = a.workspace_id
                WHERE lower(a.username) = lower(?)
                   OR (a.email <> '' AND lower(a.email) = lower(?))
                """,
                (identifier, identifier),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO auth_login_logs (username, email, success, failure_reason, created_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (identifier, identifier if "@" in identifier else "", "account not found", _utc_now()),
                )
                raise PermissionError("invalid username/email or password")

            if str(row["account_status"]).lower() in {"disabled", "inactive", "locked", "suspended", "deleted"}:
                conn.execute(
                    """
                    INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    """,
                    (row["account_id"], row["username"], row["email"], "account is not active", _utc_now()),
                )
                raise PermissionError("customer account is not active")

            # 登录防爆破：15 分钟内同账号连续失败达到上限后锁定，密码比对之前拒绝，
            # 避免攻击者无限试密码。窗口外的旧失败自然滑出，锁定自动解除。
            lock_since = _utc_ago(LOGIN_LOCK_WINDOW_SECONDS)
            failed_count = conn.execute(
                """
                SELECT COUNT(*) AS total FROM auth_login_logs
                WHERE account_id = ? AND success = 0 AND created_at > ?
                """,
                (row["account_id"], lock_since),
            ).fetchone()["total"]
            if int(failed_count) >= LOGIN_MAX_FAILURES:
                conn.execute(
                    """
                    INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    """,
                    (row["account_id"], row["username"], row["email"], "too many failed login attempts", _utc_now()),
                )
                raise PermissionError("too many failed login attempts, please try again later")

            if not _verify_password(password, row["salt"], row["password_hash"], int(row["iterations"])):
                conn.execute(
                    """
                    INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    """,
                    (row["account_id"], row["username"], row["email"], "bad password", _utc_now()),
                )
                raise PermissionError("invalid username/email or password")

            # 单端登录限制（按客户端类型分组）：同一 client_type 分组内存在"活跃且
            # 未失联"的平台会话时禁止再次登录；手机端与 PC 端属于两类并行终端，
            # 互不顶替（手机踢手机、PC 踢 PC，跨端不互踢）。
            # 失联判定：前端会周期性心跳刷新 last_used_at；超过阈值未心跳视为
            # 已关闭页面/断线，此时允许重新登录并撤销同组旧会话，避免用户被锁死。
            now = _utc_now()
            client_type = _normalize_client_type(payload.get("client_type"))
            stale_before = _utc_ago(SESSION_STALE_SECONDS)
            active_session = conn.execute(
                """
                SELECT session_id, last_used_at FROM auth_platform_sessions
                WHERE account_id = ?
                  AND client_type = ?
                  AND revoked_at = ''
                  AND expires_at > ?
                """,
                (row["account_id"], client_type, now),
            ).fetchone()
            revoked_token_hashes: list[str] = []
            # 多端并存开关（2026-10-22 起默认开启）。
            #
            # 原行为是「同一 client_type 只允许一个活跃会话」：第二个端登录要么被
            # 403 拒绝（得干等 SESSION_STALE_SECONDS=3600），要么带 force 把对方
            # 撤销。线上实测同一账号一台机器上两个端互相踢了一整天（10-21 单账号
            # 26 次强制登录、18 组同一秒双登录），用户看到的就是「老是掉线」。
            #
            # 关掉互斥后每个端各拿各的 token，互不影响。计费按 account 走，不按
            # session 计数，所以多开会话不影响扣费；会话仍有 expires_at 与清理。
            #
            # 需要退回旧行为：设 WH_SINGLE_SESSION_PER_CLIENT_TYPE=1 并重启。
            if active_session is not None and not ALLOW_MULTI_SESSION:
                last_used = str(active_session["last_used_at"] or "")
                still_active = bool(last_used and last_used >= stale_before)
                if still_active and not force:
                    conn.execute(
                        """
                        INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                        VALUES (?, ?, ?, 0, ?, ?)
                        """,
                        (row["account_id"], row["username"], row["email"], "账号已在同类设备登录", now),
                    )
                    raise PermissionError("该账号已在其他设备登录，请先退出后再登录")
                if still_active and force:
                    # 用户明确选择强制登录：撤销同组旧会话，旧端下次请求收到 401 被顶替提示。
                    conn.execute(
                        """
                        INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                        VALUES (?, ?, ?, 1, ?, ?)
                        """,
                        (row["account_id"], row["username"], row["email"], "强制登录，撤销同类型其他设备会话", now),
                    )
                # 撤销同 client_type 分组内所有未撤销会话（含已失联会话），
                # 并收集 token_hash 供上层立即失效会话缓存。
                revoked_token_hashes = [
                    str(item["token_hash"])
                    for item in conn.execute(
                        """
                        SELECT token_hash FROM auth_platform_sessions
                        WHERE account_id = ? AND client_type = ? AND revoked_at = ''
                        """,
                        (row["account_id"], client_type),
                    ).fetchall()
                ]
                conn.execute(
                    """
                    UPDATE auth_platform_sessions
                    SET revoked_at = ?
                    WHERE account_id = ? AND client_type = ? AND revoked_at = ''
                    """,
                    (now, row["account_id"], client_type),
                )

            conn.execute(
                """
                UPDATE auth_accounts
                SET login_status = 'online', updated_at = ?
                WHERE account_id = ?
                """,
                (now, row["account_id"]),
            )
            conn.execute(
                """
                INSERT INTO auth_login_logs (account_id, username, email, success, created_at)
                VALUES (?, ?, ?, 1, ?)
                """,
                (row["account_id"], row["username"], row["email"], now),
            )

            return CustomerAuthResult(
                customer_id=row["account_id"],
                username=row["username"],
                email=row["email"],
                account_status=row["account_status"],
                login_status="online",
                role=row["role"],
                workspace_code=row["workspace_code"] or DEFAULT_WORKSPACE_CODE,
                workspace_name=row["workspace_name"] or DEFAULT_WORKSPACE_NAME,
                raw={
                    "provider": "sqlite",
                    "account_id": row["account_id"],
                    "login_status": "online",
                    "client_type": client_type,
                    "revoked_token_hashes": revoked_token_hashes,
                },
            )

    def register(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        username = _text(payload, "username")
        email = _normalize_email(_text(payload, "email"))
        email_code = _text(payload, "email_code")
        password = _text(payload, "password")
        # 邀请码可选：未填写时默认归属到公共邀请码 MAINPG-448N-ZKP6。
        invitation_code = _text(payload, "invitation_code") or "MAINPG-448N-ZKP6"
        if not username:
            raise ValueError("username is required")
        if not re.fullmatch(r"\d{6}", email_code):
            raise ValueError("a valid 6-digit email code is required")
        if not password or len(password) < 6:
            raise ValueError("password must be at least 6 characters")

        verification_id = self._validate_email_code(email, email_code, purpose="register")

        # 初版阶段所有自注册用户统一授予 admin，方便本地工作台直接操作系统配置。
        # 后续如需权限分级，再改回 operator 并通过邀请/分配流程授予角色。
        role = "admin"
        workspace_code = _text(payload, "workspace_code") or DEFAULT_WORKSPACE_CODE
        workspace_name = _text(payload, "workspace_name") or DEFAULT_WORKSPACE_NAME
        account_id = _account_id(username, email)
        salt = secrets.token_hex(16)
        password_hash = _hash_password(password, salt, DEFAULT_ITERATIONS)
        now = _utc_now()

        try:
            with transaction(self.database_path) as conn:
                # Re-check inside the account-creation transaction so the same
                # verification cannot be consumed by two concurrent requests.
                verification = conn.execute(
                    """
                    SELECT verification_id, token_hash, expires_at, attempts
                    FROM auth_email_verifications
                    WHERE verification_id = ? AND email = ? AND purpose = 'register' AND used_at = ''
                    """,
                    (verification_id, email),
                ).fetchone()
                expected_code_hash = _email_code_digest(
                    self.email_code_secret,
                    verification_id,
                    email,
                    "register",
                    email_code,
                )
                if (
                    verification is None
                    or str(verification["expires_at"]) <= now
                    or int(verification["attempts"]) >= EMAIL_CODE_MAX_ATTEMPTS
                    or not hmac.compare_digest(str(verification["token_hash"]), expected_code_hash)
                ):
                    raise PermissionError("invalid or expired email code")

                # 校验邀请码：存在、未过期、未用尽，通过后 used_count + 1
                row = conn.execute(
                    """
                    SELECT code, max_uses, used_count, expires_at, grant_points, grant_plan_type
                    FROM invitation_codes
                    WHERE code = ?
                    """,
                    (invitation_code,),
                ).fetchone()
                if row is None:
                    raise ValueError("invitation code is invalid")
                if _invitation_expired(str(row["expires_at"] or "")):
                    raise ValueError("invitation code has expired")
                if row["used_count"] >= row["max_uses"]:
                    raise ValueError("invitation code has been used up")
                conn.execute(
                    "UPDATE invitation_codes SET used_count = used_count + 1 WHERE code = ?",
                    (invitation_code,),
                )

                workspace_row = conn.execute(
                    "SELECT workspace_id FROM workspaces WHERE workspace_code = ?",
                    (workspace_code,),
                ).fetchone()
                workspace_id = workspace_row["workspace_id"] if workspace_row else workspace_code
                conn.execute(
                    """
                    INSERT INTO workspaces (
                        workspace_id, workspace_code, workspace_name, status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, 'active', ?, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        workspace_code = excluded.workspace_code,
                        workspace_name = excluded.workspace_name,
                        updated_at = excluded.updated_at
                    """,
                    (workspace_id, workspace_code, workspace_name, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO auth_accounts (
                        account_id, username, email, display_name, role, workspace_id,
                        account_status, email_verified_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    """,
                    (
                        account_id,
                        username,
                        email,
                        _text(payload, "display_name") or username,
                        role,
                        workspace_id,
                        now,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO auth_password_credentials (
                        account_id, password_hash, salt, algorithm, iterations, updated_at
                    )
                    VALUES (?, ?, ?, 'pbkdf2_sha256', ?, ?)
                    """,
                    (account_id, password_hash, salt, DEFAULT_ITERATIONS, now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO user_roles (
                        account_id, workspace_id, role, assigned_by, assigned_at
                    )
                    VALUES (?, ?, 'admin', 'self_register', ?)
                    """,
                    (account_id, workspace_id, now),
                )
                conn.execute(
                    """
                    INSERT INTO invitation_code_usages (
                        code, account_id, username, email, used_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (invitation_code, account_id, username, email, now),
                )
                # 邀请码携带的发放积分：一次性进该账号永久充值池（幂等：按账号+码）。
                granted_points = int(row["grant_points"] or 0)
                grant_plan_type = str(row["grant_plan_type"] or "")
                if granted_points > 0:
                    grant_points_to_wallet(
                        conn,
                        account_id=account_id,
                        workspace_id=workspace_id,
                        points=granted_points,
                        source_type="invitation_register",
                        source_id=invitation_code,
                        idempotency_key=f"invitation_grant:{account_id}:{invitation_code}",
                        metadata={
                            "code": invitation_code,
                            "channel": "register",
                            "plan_type": grant_plan_type,
                        },
                    )
                if grant_plan_type:
                    # 企业版邀请码：注册账号同时获得同等企业版权益（4 周每周可领 1000）。
                    _ensure_wallet(conn, account_id, workspace_id)
                    _activate_plan(conn, account_id, now, plan_type=grant_plan_type)
                conn.execute(
                    "UPDATE auth_email_verifications SET used_at = ? WHERE verification_id = ? AND used_at = ''",
                    (now, verification_id),
                )
        except Exception as exc:
            message = str(exc)
            if "auth_accounts" in message or "auth_password_credentials" in message:
                raise ValueError("username or email already exists") from exc
            raise

        return CustomerAuthActionResult(
            ok=True,
            message="account registered",
            raw={
                "account_id": account_id,
                "username": username,
                "email": email,
                "role": role,
                "workspace_code": workspace_code,
            },
        )

    def activate(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        identifier = _text(payload, "account_id") or _text(payload, "username") or _text(payload, "email")
        if not identifier:
            raise ValueError("account_id, username or email is required")
        with transaction(self.database_path) as conn:
            result = conn.execute(
                """
                UPDATE auth_accounts
                SET account_status = 'active', email_verified_at = ?, updated_at = ?
                WHERE account_id = ?
                   OR lower(username) = lower(?)
                   OR (email <> '' AND lower(email) = lower(?))
                """,
                (_utc_now(), _utc_now(), identifier, identifier, identifier),
            )
            if result.rowcount == 0:
                raise ValueError("account not found")
        return CustomerAuthActionResult(ok=True, message="account activated")

    def email_code(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        self._require_email_verification()
        email = _normalize_email(_text(payload, "email"))
        purpose = _text(payload, "purpose").lower() or "register"
        if purpose not in {"register", "reset_password", "change_username"}:
            raise ValueError("unsupported email code purpose")

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        hourly_cutoff = (now_dt - timedelta(hours=1)).isoformat(timespec="seconds")
        resend_cutoff = (now_dt - timedelta(seconds=EMAIL_CODE_RESEND_SECONDS)).isoformat(timespec="seconds")
        request_ip = _text(payload, "request_ip")

        # register 对已注册邮箱明确提示已注册（产品要求，不再伪装成功）；
        # reset_password/change_username 对未注册邮箱仍返回成功假响应。
        with transaction(self.database_path) as conn:
            existing_account = conn.execute(
                "SELECT 1 FROM auth_accounts WHERE lower(email) = lower(?)",
                (email,),
            ).fetchone()
            if purpose == "register" and existing_account is not None:
                raise ValueError("username or email already exists")
            if purpose == "reset_password" and existing_account is None:
                return _email_code_success()
            if purpose == "change_username" and existing_account is None:
                return _email_code_success()

            recently_sent = conn.execute(
                """
                SELECT 1 FROM auth_email_verifications
                WHERE email = ? AND purpose = ? AND created_at > ?
                LIMIT 1
                """,
                (email, purpose, resend_cutoff),
            ).fetchone()
            if recently_sent is not None:
                raise ValueError("please wait 60 seconds before requesting another email code")

            email_hourly_count = conn.execute(
                """
                SELECT COUNT(*) AS total FROM auth_email_verifications
                WHERE email = ? AND purpose = ? AND created_at > ?
                """,
                (email, purpose, hourly_cutoff),
            ).fetchone()["total"]
            if int(email_hourly_count) >= EMAIL_CODE_EMAIL_HOURLY_LIMIT:
                raise ValueError("too many email code requests; please try again later")

            if request_ip:
                ip_hourly_count = conn.execute(
                    """
                    SELECT COUNT(*) AS total FROM auth_email_verifications
                    WHERE request_ip = ? AND created_at > ?
                    """,
                    (request_ip, hourly_cutoff),
                ).fetchone()["total"]
                if int(ip_hourly_count) >= EMAIL_CODE_IP_HOURLY_LIMIT:
                    raise ValueError("too many email code requests; please try again later")

            verification_id = f"email_{secrets.token_urlsafe(20)}"
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires_at = (now_dt + EMAIL_CODE_TTL).isoformat(timespec="seconds")
            code_hash = _email_code_digest(
                self.email_code_secret,
                verification_id,
                email,
                purpose,
                code,
            )
            conn.execute(
                """
                INSERT INTO auth_email_verifications (
                    verification_id, account_id, email, token_hash, purpose,
                    expires_at, used_at, attempts, created_at, request_ip, user_agent
                )
                VALUES (?, '', ?, ?, ?, ?, '', 0, ?, ?, ?)
                """,
                (
                    verification_id,
                    email,
                    code_hash,
                    purpose,
                    expires_at,
                    now,
                    request_ip,
                    _text(payload, "user_agent"),
                ),
            )

        try:
            assert self.email_sender is not None
            self.email_sender.send_verification_code(email, code)
        except EmailDeliveryError as exc:
            with transaction(self.database_path) as conn:
                conn.execute(
                    "DELETE FROM auth_email_verifications WHERE verification_id = ? AND used_at = ''",
                    (verification_id,),
                )
            raise CustomerAuthUnavailable("verification email could not be sent") from exc
        except Exception as exc:
            with transaction(self.database_path) as conn:
                conn.execute(
                    "DELETE FROM auth_email_verifications WHERE verification_id = ? AND used_at = ''",
                    (verification_id,),
                )
            raise CustomerAuthUnavailable("verification email could not be sent") from exc

        with transaction(self.database_path) as conn:
            conn.execute(
                """
                UPDATE auth_email_verifications
                SET used_at = ?
                WHERE email = ? AND purpose = ? AND verification_id <> ? AND used_at = ''
                """,
                (now, email, purpose, verification_id),
            )
        return _email_code_success()

    def _require_email_verification(self) -> None:
        if self.email_sender is None or len(self.email_code_secret) < 32:
            raise CustomerAuthUnavailable("email verification service is not configured")

    def _validate_email_code(self, email: str, code: str, *, purpose: str) -> str:
        self._require_email_verification()
        now = _utc_now()
        verification_id = ""
        error = ""
        with transaction(self.database_path) as conn:
            row = conn.execute(
                """
                SELECT verification_id, token_hash, expires_at, attempts
                FROM auth_email_verifications
                WHERE email = ? AND purpose = ? AND used_at = ''
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (email, purpose),
            ).fetchone()
            if row is None or str(row["expires_at"]) <= now:
                error = "invalid or expired email code"
            elif int(row["attempts"]) >= EMAIL_CODE_MAX_ATTEMPTS:
                error = "too many invalid email code attempts"
            else:
                verification_id = str(row["verification_id"])
                actual_hash = _email_code_digest(
                    self.email_code_secret,
                    verification_id,
                    email,
                    purpose,
                    code,
                )
                if not hmac.compare_digest(str(row["token_hash"]), actual_hash):
                    conn.execute(
                        "UPDATE auth_email_verifications SET attempts = attempts + 1 WHERE verification_id = ?",
                        (verification_id,),
                    )
                    error = "invalid or expired email code"
        if error:
            raise PermissionError(error)
        return verification_id

    def change_password(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        identifier = _text(payload, "account_id") or _text(payload, "username") or _text(payload, "email")
        current_password = _text(payload, "current_password") or _text(payload, "old_password")
        new_password = _text(payload, "new_password") or _text(payload, "password")
        if not identifier:
            raise ValueError("account_id, username or email is required")
        if not current_password:
            raise ValueError("current password is required")
        if not new_password or len(new_password) < 6:
            raise ValueError("new password must be at least 6 characters")

        with transaction(self.database_path) as conn:
            row = _find_account_with_password(conn, identifier)
            if row is None:
                _log_security_event(conn, "", "change_password", False, {"reason": "account not found"})
                raise PermissionError("invalid username/email or password")
            if not _verify_password(current_password, row["salt"], row["password_hash"], int(row["iterations"])):
                _log_security_event(conn, row["account_id"], "change_password", False, {"reason": "bad current password"})
                raise PermissionError("invalid username/email or password")

            _update_password(conn, row["account_id"], new_password)
            _revoke_platform_sessions(conn, row["account_id"])
            _log_security_event(conn, row["account_id"], "change_password", True)

        return CustomerAuthActionResult(ok=True, message="password changed")

    def forgot_password(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        identifier = _text(payload, "account_id") or _text(payload, "username") or _text(payload, "email")
        if not identifier:
            raise ValueError("account_id, username or email is required")

        # 无论账号是否存在都返回同一话术，避免被用来探测账号；验证码只发到
        # 已注册账号的邮箱。不再直接返回 reset_token。
        with transaction(self.database_path) as conn:
            row = _find_account(conn, identifier)
            if row is None:
                _log_security_event(conn, "", "forgot_password", False, {"identifier": identifier, "reason": "account not found"})
                account_email = ""
            else:
                _log_security_event(conn, row["account_id"], "forgot_password", True, {"email": row["email"]})
                account_email = str(row["email"])

        if account_email:
            self.email_code(
                {
                    "email": account_email,
                    "purpose": "reset_password",
                    "request_ip": _text(payload, "request_ip"),
                    "user_agent": _text(payload, "user_agent"),
                }
            )

        return CustomerAuthActionResult(
            ok=True,
            message="if the account exists, a verification code has been sent to its email",
        )

    def change_username(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        """修改登录用户名：需已登录（account_id）+ 绑定邮箱验证码（purpose=change_username）。

        规则：30 天限一次、新名 3~32 字符（中英文/数字/下划线/连字符）、
        工作区范围内唯一、验证码一次性消费。成功/失败均写 auth_security_events。
        """
        self._require_email_verification()
        account_id = _text(payload, "account_id")
        new_username = _text(payload, "new_username").strip()
        code = _text(payload, "code") or _text(payload, "email_code")
        if not account_id:
            raise PermissionError("missing account")
        if not new_username:
            raise ValueError("username is required")
        if not 3 <= len(new_username) <= 32:
            raise ValueError("username must be 3-32 characters")
        if not re.fullmatch(r"[\w\u4e00-\u9fa5-]+", new_username):
            raise ValueError("username contains unsupported characters")
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("a valid 6-digit email code is required")
        now = _utc_now()

        with transaction(self.database_path) as conn:
            account = conn.execute(
                "SELECT username, email FROM auth_accounts WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if account is None:
                raise PermissionError("account not found")
            old_username = str(account["username"] or "")
            email = _normalize_email(str(account["email"] or ""))
            if not email:
                _log_security_event(conn, account_id, "change_username", False, {"reason": "no bound email"})
                raise PermissionError("a verified email is required to change username")
            if new_username == old_username:
                raise ValueError("new username must be different from the current one")

        # 验证码校验（内部自开事务，错码 attempts 递增并抛出）。
        verification_id = self._validate_email_code(email, code, purpose="change_username")

        with transaction(self.database_path) as conn:
            # 频率限制：30 天内只允许成功改一次。
            cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
            recent = conn.execute(
                """
                SELECT 1 FROM auth_security_events
                WHERE account_id = ? AND event_type = 'change_username' AND success = 1
                  AND created_at > ?
                LIMIT 1
                """,
                (account_id, cutoff),
            ).fetchone()
            if recent is not None:
                _log_security_event(conn, account_id, "change_username", False, {"reason": "rate limited"})
                raise PermissionError("username can only be changed once every 30 days")

            taken = conn.execute(
                "SELECT 1 FROM auth_accounts WHERE lower(username) = lower(?) AND account_id <> ?",
                (new_username, account_id),
            ).fetchone()
            if taken is not None:
                _log_security_event(conn, account_id, "change_username", False, {"reason": "username taken"})
                raise ValueError("username already taken")

            # 与重置密码一致：事务内二次校验，防止同一验证码被并发消费。
            verification = conn.execute(
                """
                SELECT token_hash, expires_at, attempts
                FROM auth_email_verifications
                WHERE verification_id = ? AND email = ? AND purpose = 'change_username' AND used_at = ''
                """,
                (verification_id, email),
            ).fetchone()
            expected_code_hash = _email_code_digest(
                self.email_code_secret,
                verification_id,
                email,
                "change_username",
                code,
            )
            if (
                verification is None
                or str(verification["expires_at"]) <= now
                or int(verification["attempts"]) >= EMAIL_CODE_MAX_ATTEMPTS
                or not hmac.compare_digest(str(verification["token_hash"]), expected_code_hash)
            ):
                _log_security_event(conn, account_id, "change_username", False, {"reason": "invalid code"})
                raise PermissionError("invalid or expired email code")

            conn.execute(
                "UPDATE auth_accounts SET username = ?, updated_at = ? WHERE account_id = ?",
                (new_username, now, account_id),
            )
            conn.execute(
                "UPDATE auth_email_verifications SET used_at = ? WHERE verification_id = ? AND used_at = ''",
                (now, verification_id),
            )
            _log_security_event(
                conn,
                account_id,
                "change_username",
                True,
                {"old_username": old_username, "new_username": new_username},
            )

        return CustomerAuthActionResult(ok=True, message="username changed")

    def reset_password(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        new_password = _text(payload, "new_password") or _text(payload, "password")
        if not new_password or len(new_password) < 6:
            raise ValueError("new password must be at least 6 characters")
        now = _utc_now()

        # 兼容旧的一次性 reset token 方式（历史遗留，已不再由 forgot-password 生成）。
        reset_token = _text(payload, "reset_token") or _text(payload, "token")
        if reset_token:
            token_hash = _hash_token(reset_token)
            with transaction(self.database_path) as conn:
                row = conn.execute(
                    """
                    SELECT reset_id, account_id
                    FROM auth_password_reset_tokens
                    WHERE token_hash = ?
                      AND used_at = ''
                      AND expires_at > ?
                    """,
                    (token_hash, now),
                ).fetchone()
                if row is None:
                    _log_security_event(conn, "", "reset_password", False, {"reason": "invalid or expired reset token"})
                    raise PermissionError("invalid or expired reset token")

                _update_password(conn, row["account_id"], new_password)
                conn.execute(
                    "UPDATE auth_password_reset_tokens SET used_at = ? WHERE reset_id = ?",
                    (now, row["reset_id"]),
                )
                _revoke_platform_sessions(conn, row["account_id"])
                _log_security_event(conn, row["account_id"], "reset_password", True, {"reset_id": row["reset_id"]})
            return CustomerAuthActionResult(ok=True, message="password reset")

        # 邮箱验证码方式：email + code + new_password。
        email = _normalize_email(_text(payload, "email"))
        code = _text(payload, "code") or _text(payload, "email_code")
        if not email:
            raise ValueError("reset_token or email is required")
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("a valid 6-digit email code is required")

        verification_id = self._validate_email_code(email, code, purpose="reset_password")
        with transaction(self.database_path) as conn:
            # 与注册一致：在修改密码事务内二次校验，防止同一验证码被并发消费。
            verification = conn.execute(
                """
                SELECT token_hash, expires_at, attempts
                FROM auth_email_verifications
                WHERE verification_id = ? AND email = ? AND purpose = 'reset_password' AND used_at = ''
                """,
                (verification_id, email),
            ).fetchone()
            expected_code_hash = _email_code_digest(
                self.email_code_secret,
                verification_id,
                email,
                "reset_password",
                code,
            )
            if (
                verification is None
                or str(verification["expires_at"]) <= now
                or int(verification["attempts"]) >= EMAIL_CODE_MAX_ATTEMPTS
                or not hmac.compare_digest(str(verification["token_hash"]), expected_code_hash)
            ):
                raise PermissionError("invalid or expired email code")

            account = conn.execute(
                "SELECT account_id FROM auth_accounts WHERE lower(email) = lower(?)",
                (email,),
            ).fetchone()
            if account is None:
                raise ValueError("account not found")

            _update_password(conn, account["account_id"], new_password)
            conn.execute(
                "UPDATE auth_email_verifications SET used_at = ? WHERE verification_id = ? AND used_at = ''",
                (now, verification_id),
            )
            _revoke_platform_sessions(conn, account["account_id"])
            _log_security_event(conn, account["account_id"], "reset_password", True, {"via": "email_code"})

        return CustomerAuthActionResult(ok=True, message="password reset")

    def password_reset(self, payload: dict[str, Any]) -> CustomerAuthActionResult:
        # 安全：统一走邮箱验证码流程（reset_password），禁止无凭证直接改密。
        return self.reset_password(payload)

    def _log_login(self, account_id: str, username: str, email: str, success: bool, reason: str) -> None:
        # 本地登录日志文件（login.log，与 runtime.log 同目录），按事件详细记录。
        _log = business_logger("login")
        if success:
            _log.info(
                "登录成功 | account=%s | username=%s | email=%s",
                account_id or "-", username or "-", email or "-")
        else:
            _log.warning(
                "登录失败 | account=%s | username=%s | email=%s | reason=%s",
                account_id or "-", username or "-", email or "-", reason or "-")
        with transaction(self.database_path) as conn:
            conn.execute(
                """
                INSERT INTO auth_login_logs (account_id, username, email, success, failure_reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (account_id, username, email, 1 if success else 0, reason, _utc_now()),
            )


def _hash_password(password: str, salt: str, iterations: int) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), iterations)
    return digest.hex()


def _verify_password(password: str, salt: str, expected_hash: str, iterations: int) -> bool:
    actual = _hash_password(password, salt, iterations)
    return hmac.compare_digest(actual, str(expected_hash or ""))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _email_code_digest(secret: str, verification_id: str, email: str, purpose: str, code: str) -> str:
    message = "\0".join((verification_id, email, purpose, code)).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _normalize_client_type(value: Any) -> str:
    """归一化客户端类型：手机端上报 mobile（兼容 app/android/ios 等别名），
    其余（含未上报）一律视为 PC 端，保证既有客户端行为不变。"""
    text = str(value or "").strip().lower()
    if text in _MOBILE_CLIENT_ALIASES:
        return CLIENT_TYPE_MOBILE
    return CLIENT_TYPE_PC


def _normalize_email(value: str) -> str:
    candidate = str(value or "").strip().casefold()
    if not candidate or len(candidate) > 254 or candidate.count("@") != 1:
        raise ValueError("a valid email is required")
    local_part, domain = candidate.rsplit("@", 1)
    try:
        ascii_domain = domain.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("a valid email is required") from exc
    if (
        not local_part
        or len(local_part) > 64
        or local_part.startswith(".")
        or local_part.endswith(".")
        or ".." in local_part
        or not re.fullmatch(r"[^\s@]+", local_part)
        or not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", ascii_domain)
    ):
        raise ValueError("a valid email is required")
    return f"{local_part}@{ascii_domain}"


def _email_code_success() -> CustomerAuthActionResult:
    return CustomerAuthActionResult(
        ok=True,
        message="if the email can be used, a verification code has been sent",
        raw={"cooldown_seconds": EMAIL_CODE_RESEND_SECONDS, "expires_in_seconds": int(EMAIL_CODE_TTL.total_seconds())},
    )


def _find_account(conn: Any, identifier: str) -> Any:
    return conn.execute(
        """
        SELECT account_id, username, email, account_status
        FROM auth_accounts
        WHERE account_id = ?
           OR lower(username) = lower(?)
           OR (email <> '' AND lower(email) = lower(?))
        """,
        (identifier, identifier, identifier),
    ).fetchone()


def _find_account_with_password(conn: Any, identifier: str) -> Any:
    return conn.execute(
        """
        SELECT
            a.account_id,
            a.username,
            a.email,
            a.account_status,
            c.password_hash,
            c.salt,
            c.iterations
        FROM auth_accounts a
        JOIN auth_password_credentials c ON c.account_id = a.account_id
        WHERE a.account_id = ?
           OR lower(a.username) = lower(?)
           OR (a.email <> '' AND lower(a.email) = lower(?))
        """,
        (identifier, identifier, identifier),
    ).fetchone()


def _update_password(conn: Any, account_id: str, password: str) -> None:
    now = _utc_now()
    salt = secrets.token_hex(16)
    password_hash = _hash_password(password, salt, DEFAULT_ITERATIONS)
    conn.execute(
        """
        UPDATE auth_password_credentials
        SET password_hash = ?, salt = ?, algorithm = 'pbkdf2_sha256', iterations = ?, updated_at = ?
        WHERE account_id = ?
        """,
        (password_hash, salt, DEFAULT_ITERATIONS, now, account_id),
    )
    conn.execute(
        "UPDATE auth_accounts SET updated_at = ? WHERE account_id = ?",
        (now, account_id),
    )


def _revoke_platform_sessions(conn: Any, account_id: str) -> None:
    conn.execute(
        """
        UPDATE auth_platform_sessions
        SET revoked_at = ?
        WHERE account_id = ? AND revoked_at = ''
        """,
        (_utc_now(), account_id),
    )


def _log_security_event(
    conn: Any,
    account_id: str,
    event_type: str,
    success: bool,
    metadata: dict[str, Any] | None = None,
) -> None:
    # 本地登录日志文件（login.log）一并记录安全事件（改密/忘记密码/重置/激活等）。
    try:
        _log = business_logger("login")
        if success:
            _log.info(
                "安全事件 | account=%s | event=%s | result=success",
                account_id or "-", event_type)
        else:
            _log.warning(
                "安全事件 | account=%s | event=%s | result=failure | metadata=%s",
                account_id or "-", event_type,
                json.dumps({k: str(v)[:200] for k, v in (metadata or {}).items()},
                           ensure_ascii=False))
    except Exception:  # noqa: BLE001 日志绝不反向影响安全事件落库
        pass
    conn.execute(
        """
        INSERT INTO auth_security_events (
            event_id, account_id, event_type, success, metadata_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            f"sec_{secrets.token_urlsafe(20)}",
            account_id,
            event_type,
            1 if success else 0,
            json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
            _utc_now(),
        ),
    )


ACTION_LOG_RETENTION_DAYS = 90
ACTION_LOG_MAX_ROWS = 2_000_000
ACTION_LOG_PURGE_BATCH = 5_000
FEEDBACK_RETENTION_DAYS = 14
FEEDBACK_PURGE_BATCH = 500

# 操作日志保留策略与后台页面文案（"服务器自动保留最近三个月"）对齐。
# 两类表写入方不同、时间格式也不同（admin_operation_logs 为北京时间、
# action_logs 为 UTC），因此统一用 SQLite datetime() 归一化后再比较，
# 避免不同时区偏移的字符串直接比大小。
_ACTION_LOG_TABLES = ("admin_operation_logs", "action_logs")


def purge_expired_action_logs(
    database_path: Path,
    *,
    days: int = ACTION_LOG_RETENTION_DAYS,
    max_rows: int = ACTION_LOG_MAX_ROWS,
    batch: int = ACTION_LOG_PURGE_BATCH,
) -> int:
    """Delete outdated operation-log rows; batched to avoid long transactions.

    Two rules, applied in order: rows older than ``days`` days, then — as a
    row-count backstop against a sudden burst — anything beyond the newest
    ``max_rows`` rows. Returns the number of rows removed. Runs daily from
    the auth server maintenance thread; all exceptions are intentionally
    swallowed by the caller so retention can never affect request handling.
    """
    removed = 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with transaction(database_path) as conn:
        for table in _ACTION_LOG_TABLES:
            try:
                conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{table}_created_at ON {table}(created_at)"
                )
            except sqlite3.Error:
                pass
    for table in _ACTION_LOG_TABLES:
        while True:
            with transaction(database_path) as conn:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN ("
                    f"SELECT rowid FROM {table} "
                    f"WHERE datetime(created_at) < datetime(?) LIMIT {batch})",
                    (cutoff,),
                )
                deleted = cursor.rowcount
            removed += deleted
            if deleted < batch:
                break
        while True:
            with transaction(database_path) as conn:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN ("
                    f"SELECT rowid FROM {table} "
                    f"ORDER BY rowid DESC LIMIT {batch} OFFSET {max_rows})"
                )
                deleted = cursor.rowcount
            removed += deleted
            if deleted < batch:
                break
    return removed


def refresh_stale_login_status(database_path: Path) -> int:
    """把"所有平台会话均已过期/撤销"的账号从 online 回落为 offline。

    login_status 只有登录（置 online）和显式登出（置 offline）两条写入路径：
    用户直接关客户端不点退出时会永远停在 online。此函数由 auth server 的
    维护线程周期调用，让在线状态随会话生命周期自动收敛。
    """
    now = _utc_now()
    with transaction(database_path) as conn:
        cursor = conn.execute(
            """
            UPDATE auth_accounts
            SET login_status = 'offline', updated_at = ?
            WHERE login_status = 'online'
              AND NOT EXISTS (
                  SELECT 1 FROM auth_platform_sessions s
                  WHERE s.account_id = auth_accounts.account_id
                    AND s.revoked_at = ''
                    AND s.expires_at > ?
              )
            """,
            (now, now),
        )
        return int(cursor.rowcount or 0)


def purge_expired_customer_feedback(
    database_path: Path,
    *,
    days: int = FEEDBACK_RETENTION_DAYS,
    batch: int = FEEDBACK_PURGE_BATCH,
) -> int:
    """Delete customer feedback rows older than ``days`` days; batched to avoid
    long transactions. Feedback rows carry base64 images, so retention matters
    for disk usage. Runs daily from the auth server maintenance thread."""
    removed = 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    while True:
        with transaction(database_path) as conn:
            cursor = conn.execute(
                "DELETE FROM customer_feedback WHERE rowid IN ("
                "SELECT rowid FROM customer_feedback "
                f"WHERE datetime(created_at) < datetime(?) LIMIT {batch})",
                (cutoff,),
            )
            deleted = cursor.rowcount
        removed += deleted
        if deleted < batch:
            break
    return removed


def _account_id(username: str, email: str) -> str:
    seed = (email or username).strip().lower()
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"cust_{digest}"


def _normalize_role(value: str) -> str:
    text = str(value or "").strip().lower()
    if text in {"operator", "viewer", "editor"}:
        return "operator"
    return "admin"


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    return str(value).strip()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _invitation_expired(expires_at: str) -> bool:
    """Compare invitation expiry as an instant, regardless of its UTC offset."""
    if not expires_at:
        return False
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        # Preserve the old lexical behavior for any legacy non-ISO values.
        return expires_at < _utc_now()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc) < datetime.now(timezone.utc)


def _utc_ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
