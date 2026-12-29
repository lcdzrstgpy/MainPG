from __future__ import annotations

import json
import os
import hashlib
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ...runtime_logs import business_logger
from ...pod_migrations import (
    ensure_pod_migration,
    pod_migration_effect_is_present,
    recover_interrupted_pod_migrations,
)
from .billing_contract import PodCallOutcome, PodCallPlan, PodExecutionGrant
from .column_generation import (
    COLUMN_ROLES,
    GROUP_STATUS_FAILED,
    GROUP_STATUS_QUEUED,
    PRIMARY_ROLE,
    SHEET_STATUS_FAILED,
    SHEET_STATUS_GENERATING,
    SHEET_STATUS_QUEUED,
    group_roles_to_retry,
    group_style_indices,
    plan_style_groups,
    style_group_index,
)
from .contracts import (
    BatchCreate,
    BusinessFields,
    COMPOSITION_PANEL_KEYS,
    COMPOSITION_SCOPE_FULL,
    COMPOSITION_SCOPE_FISSION,
    COMPOSITION_SCOPES,
    FreeBatchCreate,
    FREE_PANEL_ROLES,
    GENERATION_LAYOUT_COLUMN,
    GENERATION_LAYOUT_LEGACY,
    MAX_FISSION_STYLES,
    MIN_FISSION_STYLES,
    ReplicaBatchCreate,
    SemiBatchCreate,
    grid_call_count,
    style_grid_call_count,
)
from .errors import PodExecutionExpired, safe_error_message
from .prompts import (
    PATTERN_PROMPT_VERSION,
    assign_style_elements,
    build_direct_listing_prompt,
    build_semi_pattern_base,
)
from .structure_analysis import load_structure_facts


SEMI_PLACEHOLDER_TEMPLATE_ID = "semi-pattern-placeholder"
SEMI_PLACEHOLDER_TEMPLATE_NAME = "半定制占位模板"
REPLICA_INTERNAL_TEMPLATE_NAME = "复刻内部模板"


class ReplicaBatchIdempotentReturn(Exception):
    """复刻批次已存在且请求哈希一致：携带既有 batch_id，由服务层幂等返回。"""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__(batch_id)


def _safe_error(value: object) -> str:
    return safe_error_message(value) if str(value or "").strip() else ""


def _composition_scope(value: object) -> str:
    """构图模板模块归属：full / replica / fission；非法值一律回退 full。"""

    scope = str(value or "").strip().lower()
    return scope if scope in COMPOSITION_SCOPES else COMPOSITION_SCOPE_FULL


def _normalized_composition_panels(panels: object) -> dict[str, dict[str, str]]:
    """归一四格构图为 {panel_i: {zh, en}}；容错早期只有平面文本的存量行（en 暂缺）。"""

    source = panels if isinstance(panels, Mapping) else {}
    normalized: dict[str, dict[str, str]] = {}
    for key in COMPOSITION_PANEL_KEYS:
        entry = source.get(key)
        if isinstance(entry, Mapping):
            normalized[key] = {"zh": str(entry.get("zh") or ""), "en": str(entry.get("en") or "")}
        else:
            normalized[key] = {"zh": str(entry or ""), "en": ""}
    return normalized


class PodRepositoryError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class RegistryVersionConflict(PodRepositoryError):
    """The registry changed between planning and the atomic fission write."""

    def __init__(self, expected: tuple[int, int], actual: tuple[int, int]) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"fission registry version changed: expected {expected[0]}/{expected[1]}, "
            f"actual {actual[0]}/{actual[1]}",
            409,
        )


def _journal_mode() -> str:
    """SQLite journal 模式，默认 WAL。

    2026-10-21 实测：本机文件系统上两个线程并发写同一个 WAL 库，会间歇性抛
    ``attempt to write a readonly database``（仓库外用十行脚本即可复现，约 1/8
    概率）；换成 DELETE 或 TRUNCATE 则 8/8 全过。库文件与目录都可写、库大小正常，
    所以既不是权限问题也不是业务逻辑错，是 WAL 的 -shm 竞争。

    生产环境保持 WAL（读写并发更好），只允许用环境变量在测试里切到 DELETE：

        POD_SQLITE_JOURNAL_MODE=DELETE

    不要在打包版里设这个变量 —— 那是拿并发性能换兼容性，需要单独评估。
    """
    mode = (os.environ.get("POD_SQLITE_JOURNAL_MODE") or "WAL").strip().upper()
    return mode if mode in {"WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY"} else "WAL"


def _apply_journal_mode(connection: sqlite3.Connection) -> None:
    """把连接切到目标 journal 模式，切换失败时只告警不中断。

    ``PRAGMA journal_mode=<mode>`` 只有在需要**切换**模式时才要拿排他锁；若别的
    进程/线程还连着同一个库（例如打包版和本地 dev 同时跑，或测试里残留的连接），
    直接抛 ``database is locked``。以前这里是裸执行，一旦撞锁整个 repository 构造
    就崩（2026-10-22 全量跑测试时 ``test_app_update`` import 期 `create_app()` 撞上
    就是这个）。

    journal 模式是并发优化，不是正确性前提，所以按「先读当前值 → 相同就跳过 →
    不同才切 → 切不动就放过」处理：库已经是 WAL 时这条路径零锁开销。
    """
    desired = _journal_mode()
    try:
        row = connection.execute("PRAGMA journal_mode").fetchone()
        if row is not None and str(row[0]).strip().lower() == desired.lower():
            return
        connection.execute(f"PRAGMA journal_mode={desired}")
    except sqlite3.OperationalError as exc:  # 锁竞争 / 只读介质：保持原模式即可
        business_logger("pod_processing").warning(
            "pod sqlite journal_mode=%s 切换失败，沿用当前模式: %s", desired, exc
        )


class PodCustomizationRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       migration_id TEXT PRIMARY KEY,
                       module TEXT NOT NULL,
                       applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                   )"""
            )
            migration_root = Path(__file__).with_name("migrations")
            migrations = sorted(migration_root.glob("[0-9][0-9][0-9]_*.sql"))
            migration_sql = {
                migration.stem: migration.read_text(encoding="utf-8")
                for migration in migrations
            }
            recover_interrupted_pod_migrations(connection, migration_sql)
            for migration in migrations:
                ensure_pod_migration(
                    connection,
                    migration.stem,
                    migration_sql[migration.stem],
                )

    @staticmethod
    def append_fission_registry_version(
        connection: sqlite3.Connection,
        *,
        content_hash: str,
        content_json: str,
        analysis_id: str = "",
        input_sha256: str = "",
        capability: bool | None = None,
        registry_kind: str | None = None,
    ) -> int:
        """Append one immutable registry version using the caller's transaction connection."""
        if registry_kind is not None:
            if registry_kind not in {"capability", "rule"}:
                raise ValueError("registry_kind must be capability or rule")
            capability = registry_kind == "capability"
        if capability is None:
            capability = True
        table = (
            "pod_customization_capability_registry_versions"
            if capability
            else "pod_customization_rule_registry_versions"
        )
        kind = "capability" if capability else "rule"
        existing = connection.execute(
            f"SELECT version FROM {table} WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        if existing is not None:
            connection.execute(
                "INSERT INTO pod_customization_registry_current (registry_kind, version, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(registry_kind) DO UPDATE SET version=excluded.version, updated_at=excluded.updated_at",
                (kind, int(existing[0]), _now()),
            )
            return int(existing[0])
        latest = connection.execute(f"SELECT COALESCE(MAX(version), 0) FROM {table}").fetchone()
        version = int(latest[0]) + 1
        connection.execute(
            f"INSERT INTO {table} (version, content_hash, content_json, analysis_id, input_sha256) "
            "VALUES (?, ?, ?, ?, ?)",
            (version, content_hash, content_json, analysis_id, input_sha256),
        )
        connection.execute(
            "INSERT INTO pod_customization_registry_current (registry_kind, version, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(registry_kind) DO UPDATE SET version=excluded.version, updated_at=excluded.updated_at",
            (kind, version, _now()),
        )
        return version

    @staticmethod
    def get_fission_registry_snapshot(
        connection: sqlite3.Connection,
        *,
        capability_version: int | None = None,
        rule_version: int | None = None,
    ) -> dict[str, Any]:
        def _version(kind: str, requested: int | None) -> int:
            if requested is not None:
                return int(requested)
            row = connection.execute(
                "SELECT version FROM pod_customization_registry_current WHERE registry_kind = ?", (kind,)
            ).fetchone()
            return int(row[0]) if row else 0

        cap_version = _version("capability", capability_version)
        rule_version_value = _version("rule", rule_version)
        cap_row = connection.execute(
            "SELECT content_json, content_hash FROM pod_customization_capability_registry_versions WHERE version = ?",
            (cap_version,),
        ).fetchone()
        rule_row = connection.execute(
            "SELECT content_json, content_hash FROM pod_customization_rule_registry_versions WHERE version = ?",
            (rule_version_value,),
        ).fetchone()
        if cap_version > 0 and cap_row is None:
            raise ValueError(f"unknown capability registry version: {cap_version}")
        if rule_version_value > 0 and rule_row is None:
            raise ValueError(f"unknown rule registry version: {rule_version_value}")
        cap = json.loads(cap_row[0]) if cap_row else {"capabilities": [], "product_mappings": []}
        rules = json.loads(rule_row[0]) if rule_row else {"rules": []}
        return {
            "capabilities": tuple(cap.get("capabilities", [])),
            "product_mappings": tuple(cap.get("product_mappings", [])),
            "rules": tuple(rules.get("rules", [])),
            "capability_version": cap_version,
            "rule_version": rule_version_value,
        }

    @staticmethod
    def ensure_fission_registry_pair_allowed(connection, capability_version: int, rule_version: int) -> None:
        rejected = connection.execute(
            "SELECT 1 FROM pod_customization_learning_events WHERE status='rolled_back' "
            "AND capability_version=? AND rule_version=? LIMIT 1",
            (int(capability_version), int(rule_version)),
        ).fetchone()
        if rejected:
            raise PodRepositoryError("该能力与规则组合已自动回滚，请重新分析素材后重试", 409)

    @staticmethod
    def rollback_fission_registry(
        connection: sqlite3.Connection,
        *,
        capability_version: int,
        rule_version: int,
        failed_style_indices: Sequence[int] = (),
        reason: str = "automatic rollback after consecutive failures",
        failed_capability_version: int | None = None,
        failed_rule_version: int | None = None,
    ) -> None:
        PodCustomizationRepository.ensure_fission_registry_pair_allowed(connection, capability_version, rule_version)
        for table, target in (
            ("pod_customization_capability_registry_versions", int(capability_version)),
            ("pod_customization_rule_registry_versions", int(rule_version)),
        ):
            if target > 0 and connection.execute(
                f"SELECT 1 FROM {table} WHERE version = ?", (target,)
            ).fetchone() is None:
                raise ValueError(f"unknown registry rollback target version: {target}")
        connection.execute(
            "UPDATE pod_customization_registry_current SET version = ?, updated_at = ? WHERE registry_kind = 'capability'",
            (max(0, int(capability_version)), _now()),
        )
        connection.execute(
            "UPDATE pod_customization_registry_current SET version = ?, updated_at = ? WHERE registry_kind = 'rule'",
            (max(0, int(rule_version)), _now()),
        )
        connection.execute(
            "INSERT INTO pod_customization_learning_events "
            "(candidate_json, capability_version, rule_version, status, reason) VALUES (?, ?, ?, 'rolled_back', ?)",
            (
                json.dumps({"failed_style_indices": list(failed_style_indices)}),
                failed_capability_version if failed_capability_version is not None else capability_version,
                failed_rule_version if failed_rule_version is not None else rule_version,
                reason,
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        _apply_journal_mode(connection)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    _STYLE_EVENT_ERROR_LIMIT = 500

    def record_style_event(
        self,
        batch_id: str,
        event: str,
        *,
        style_index: int = 0,
        variant_index: int = 0,
        status: str = "",
        error: str = "",
    ) -> None:
        """追加一条按款排查事件（只做一条 INSERT，不参与生成/导出逻辑）。"""
        with self._connect() as connection:
            self._insert_style_event(
                connection,
                batch_id,
                event,
                style_index=style_index,
                variant_index=variant_index,
                status=status,
                error=error,
            )

    @staticmethod
    def _insert_style_event(
        connection: sqlite3.Connection,
        batch_id: str,
        event: str,
        *,
        style_index: int = 0,
        variant_index: int = 0,
        status: str = "",
        error: str = "",
    ) -> None:
        connection.execute(
            """INSERT INTO pod_customization_style_events
               (batch_id, style_index, variant_index, event, status, error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                batch_id,
                int(style_index),
                int(variant_index),
                str(event),
                str(status or ""),
                _safe_error(error)[: PodCustomizationRepository._STYLE_EVENT_ERROR_LIMIT],
                _now(),
            ),
        )

    def _try_record_style_event(
        self,
        connection: sqlite3.Connection,
        batch_id: str,
        event: str,
        *,
        style_index: int = 0,
        variant_index: int = 0,
        status: str = "",
        error: str = "",
    ) -> None:
        """热路径旁路写入：复用既有事务连接，任何异常都吞掉，绝不影响主流程。"""
        try:
            self._insert_style_event(
                connection,
                batch_id,
                event,
                style_index=style_index,
                variant_index=variant_index,
                status=status,
                error=error,
            )
        except Exception:
            pass

    def create_asset(
        self,
        *,
        workspace_id: str,
        owner_user_id: str,
        kind: str,
        filename: str,
        relative_path: str,
        content_type: str,
        byte_size: int,
        sha256: str,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        asset_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_assets
                   (asset_id, workspace_id, owner_user_id, kind, filename, relative_path, content_type,
                    byte_size, sha256, width, height, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (asset_id, workspace_id, owner_user_id, kind, filename[:180], relative_path, content_type,
                 byte_size, sha256, width, height, now),
            )
        return self.get_asset(asset_id, workspace_id, owner_user_id)

    def get_asset(self, asset_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_assets
                   WHERE asset_id = ? AND workspace_id = ?
                     AND (owner_user_id = ? OR kind = 'template')""",
                (asset_id, workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD asset not found", 404)
        return dict(row)

    def create_template(
        self,
        *,
        workspace_id: str,
        owner_user_id: str,
        name: str,
        asset: dict[str, Any],
        source: str = "personal",
        views: Sequence[Mapping[str, Any]] = (),
        structure_facts_json: str = "",
        structure_status: str = "none",
        structure_analysis_version: str = "",
    ) -> dict[str, Any]:
        template_id = uuid.uuid4().hex
        snapshot_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_templates
                   (template_id, workspace_id, owner_user_id, name, source, asset_id, width, height,
                    structure_facts_json, structure_status, structure_analysis_version,
                    version, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (template_id, workspace_id, owner_user_id, name[:120], source, asset["asset_id"],
                 asset["width"], asset["height"], structure_facts_json, structure_status,
                 structure_analysis_version, now, now),
            )
            connection.execute(
                """INSERT INTO pod_customization_template_snapshots
                   (snapshot_id, template_id, workspace_id, owner_user_id, version, name, source,
                    asset_id, width, height, created_at)
                   VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                (snapshot_id, template_id, workspace_id, owner_user_id, name[:120], source,
                 asset["asset_id"], asset["width"], asset["height"], now),
            )
            self._insert_template_views(
                connection,
                template_id=template_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
                views=views,
                now=now,
            )
        return self.get_template(template_id, workspace_id, owner_user_id)

    @staticmethod
    def _insert_template_views(
        connection: sqlite3.Connection,
        *,
        template_id: str,
        workspace_id: str,
        owner_user_id: str,
        views: Sequence[Mapping[str, Any]],
        now: str,
    ) -> None:
        for view in views:
            connection.execute(
                """INSERT INTO pod_customization_template_views
                   (view_id, template_id, workspace_id, owner_user_id, role, asset_id,
                    width, height, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    uuid.uuid4().hex,
                    template_id,
                    workspace_id,
                    owner_user_id,
                    str(view["role"])[:32],
                    str(view["asset_id"]),
                    int(view.get("width") or 0),
                    int(view.get("height") or 0),
                    now,
                ),
            )

    def list_template_views(
        self, template_id: str, workspace_id: str, owner_user_id: str
    ) -> list[dict[str, Any]]:
        """按生图顺序返回模板的结构视图（primary → side → top → dimension）。"""
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT v.*, a.relative_path, a.content_type
                   FROM pod_customization_template_views AS v
                   JOIN pod_customization_assets AS a ON a.asset_id = v.asset_id
                   WHERE v.template_id = ? AND v.workspace_id = ? AND v.owner_user_id = ?
                   ORDER BY CASE v.role
                       WHEN 'primary' THEN 0 WHEN 'side' THEN 1
                       WHEN 'top' THEN 2 WHEN 'dimension' THEN 3 ELSE 4 END,
                       v.created_at""",
                (template_id, workspace_id, owner_user_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def replace_template_views(
        self,
        template_id: str,
        workspace_id: str,
        owner_user_id: str,
        *,
        views: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """按角色替换结构视图：提交了哪个角色就覆盖哪个，未提交的角色保留。"""
        if not views:
            return self.list_template_views(template_id, workspace_id, owner_user_id)
        now = _now()
        with self._connect() as connection:
            for view in views:
                connection.execute(
                    """DELETE FROM pod_customization_template_views
                       WHERE template_id = ? AND workspace_id = ? AND owner_user_id = ? AND role = ?""",
                    (template_id, workspace_id, owner_user_id, str(view["role"])),
                )
            self._insert_template_views(
                connection,
                template_id=template_id,
                workspace_id=workspace_id,
                owner_user_id=owner_user_id,
                views=views,
                now=now,
            )
        return self.list_template_views(template_id, workspace_id, owner_user_id)

    def update_template_structure(
        self,
        template_id: str,
        workspace_id: str,
        owner_user_id: str,
        *,
        facts_json: str,
        status: str,
        analysis_version: str,
    ) -> dict[str, Any]:
        """写入/修订结构事实表（人工确认与重跑分析都走这里）。"""
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_templates
                   SET structure_facts_json = ?, structure_status = ?, structure_analysis_version = ?,
                       updated_at = ?
                   WHERE template_id = ? AND workspace_id = ? AND owner_user_id = ? AND deleted_at = ''""",
                (facts_json, status, analysis_version, _now(), template_id, workspace_id, owner_user_id),
            )
        return self.get_template(template_id, workspace_id, owner_user_id)

    def get_template(self, template_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ? AND owner_user_id = ? AND deleted_at = ''""",
                (template_id, workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD template not found", 404)
        return dict(row)

    def list_templates(self, workspace_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_templates
                   WHERE workspace_id = ? AND owner_user_id = ? AND deleted_at = ''
                   ORDER BY updated_at DESC, template_id""",
                (workspace_id, owner_user_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_template_snapshots(self, template_id: str, workspace_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_template_snapshots
                   WHERE template_id = ? AND workspace_id = ? AND owner_user_id = ? ORDER BY version""",
                (template_id, workspace_id, owner_user_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_direct_listing_trial(
        self,
        *,
        trial_id: str,
        workspace_id: str,
        owner_user_id: str,
        template_id: str,
        status: str,
        prompt_snapshot: str,
        grid_attempt_asset_ids: list[str],
        panel_asset_ids: dict[str, str],
        public_urls: dict[str, str],
        error_message: str = "",
        title_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in {"completed", "failed"}:
            raise ValueError("invalid direct listing trial status")
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_direct_listing_trials
                   (trial_id, workspace_id, owner_user_id, template_id, status, prompt_snapshot,
                    grid_attempt_asset_ids_json, panel_asset_ids_json, public_urls_json, error_message,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trial_id,
                    workspace_id,
                    owner_user_id,
                    template_id,
                    status,
                    prompt_snapshot,
                    json.dumps(grid_attempt_asset_ids),
                    json.dumps(panel_asset_ids),
                    json.dumps(public_urls),
                    _safe_error(error_message),
                    now,
                    now,
                ),
            )
            if title_result is not None:
                self._insert_direct_title(connection, trial_id, title_result, now)
        return self.get_direct_listing_trial(trial_id, workspace_id, owner_user_id)

    def get_direct_listing_trial(
        self, trial_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_direct_listing_trials
                   WHERE trial_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (trial_id, workspace_id, owner_user_id),
            ).fetchone()
            title_row = connection.execute(
                "SELECT * FROM pod_customization_direct_listing_titles WHERE trial_id = ?",
                (trial_id,),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD direct listing trial not found", 404)
        result = dict(row)
        result["grid_attempt_asset_ids"] = json.loads(result.pop("grid_attempt_asset_ids_json"))
        result["panel_asset_ids"] = json.loads(result.pop("panel_asset_ids_json"))
        result["public_urls"] = json.loads(result.pop("public_urls_json"))
        result["title_result"] = self._decode_title_row(title_row) if title_row else None
        if result["title_result"] is not None:
            result["title_result"]["listing_ready"] = (
                result["title_result"]["status"] == "completed"
                and len([url for url in result["public_urls"].values() if url]) == 4
            )
        return result

    def list_direct_listing_trials(
        self, workspace_id: str, owner_user_id: str, *, limit: int = 20
    ) -> tuple[list[dict[str, Any]], int]:
        with self._connect() as connection:
            total = int(
                connection.execute(
                    """SELECT COUNT(*) FROM pod_customization_direct_listing_trials
                       WHERE workspace_id = ? AND owner_user_id = ?""",
                    (workspace_id, owner_user_id),
                ).fetchone()[0]
            )
            rows = connection.execute(
                """SELECT trial_id FROM pod_customization_direct_listing_trials
                   WHERE workspace_id = ? AND owner_user_id = ?
                   ORDER BY created_at DESC, trial_id LIMIT ?""",
                (workspace_id, owner_user_id, max(1, min(limit, 100))),
            ).fetchall()
        return [self.get_direct_listing_trial(row["trial_id"], workspace_id, owner_user_id) for row in rows], total

    def fail_direct_listing_trial(
        self, trial_id: str, workspace_id: str, owner_user_id: str, error_message: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_direct_listing_trials
                   SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE trial_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (_safe_error(error_message), _now(), trial_id, workspace_id, owner_user_id),
            )
        if result.rowcount != 1:
            return None
        return self.get_direct_listing_trial(trial_id, workspace_id, owner_user_id)

    def create_batch(
        self,
        workspace_id: str,
        owner_user_id: str,
        request: BatchCreate,
        *,
        batch_id: str | None = None,
        composition: Mapping[str, Any] | None = None,
        generation_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        batch_id = str(batch_id or uuid.uuid4().hex)
        now = _now()
        # 该批次冻结当时的最新构图（无则空）：prompt_snapshot 内嵌用户四格画面指令的英文文本，可复现。
        raw_panels = composition.get("panels") if isinstance(composition, Mapping) else None
        en_panels = {
            key: entry["en"] for key, entry in _normalized_composition_panels(raw_panels).items()
        }
        composition_json = json.dumps(composition, ensure_ascii=False) if composition else ""
        # New batches are isolated from legacy batches by a companion row.  Do
        # not reinterpret an existing batch while another runtime is working it.
        column_layout = request.generation_layout == GENERATION_LAYOUT_COLUMN
        group_count = request.count // 4 if column_layout else 0
        # 列式生成：每组 4 角色 × 2 次图片调用 + 每款 5 次标题调用（方案 §8）。
        initial_calls = (
            group_count * 8 + request.count * 5
            if column_layout
            else style_grid_call_count(request.count)
        )
        max_refills = 0
        art_direction = request.art_direction
        art_direction_json = (
            json.dumps(art_direction.model_dump(), ensure_ascii=False)
            if art_direction is not None
            else ""
        )
        with self._connect() as connection:
            template = connection.execute(
                """SELECT * FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ? AND deleted_at = ''""",
                (request.template_id, workspace_id),
            ).fetchone()
            if template is None:
                raise PodRepositoryError("POD template not found", 404)
            snapshot = connection.execute(
                """SELECT * FROM pod_customization_template_snapshots
                   WHERE template_id = ? AND workspace_id = ? AND version = ?""",
                (request.template_id, workspace_id, template["version"]),
            ).fetchone()
            if snapshot is None:
                raise PodRepositoryError("POD template snapshot is unavailable", 409)
            # 结构事实表与视图角色一并冻结进 prompt_snapshot：批次重放/续跑时
            # 不再依赖模板的当前状态（模板可被人工修正，但历史批次不漂移）。
            extra_roles = tuple(
                str(row["role"])
                for row in connection.execute(
                    """SELECT role FROM pod_customization_template_views
                       WHERE template_id = ? AND workspace_id = ? AND role IN ('side', 'top')
                       ORDER BY CASE role WHEN 'side' THEN 0 WHEN 'top' THEN 1 ELSE 2 END""",
                    (request.template_id, workspace_id),
                )
            )
            structure_facts = load_structure_facts(template["structure_facts_json"])
            reference_view_roles = ("primary", *extra_roles)
            if column_layout:
                # 列式生成的 L1 快照只保留共享底座；每轮真实提示词冻结在 group_sheets。
                from .column_prompts import build_column_base_prompt

                prompt_snapshot = build_column_base_prompt(
                    request.business_fields,
                    request.creative_prompt,
                    structure_facts=structure_facts,
                    reference_view_roles=reference_view_roles,
                )
            else:
                prompt_snapshot = build_direct_listing_prompt(
                    request.business_fields,
                    request.creative_prompt,
                    composition=en_panels,
                    structure_facts=structure_facts,
                    reference_view_roles=reference_view_roles,
                )
            meta = dict(generation_meta or {})
            if column_layout:
                meta.setdefault("prompt_version", PATTERN_PROMPT_VERSION)
                meta.setdefault(
                    "style_groups",
                    [list(group.style_indices) for group in plan_style_groups(request.count)],
                )
                meta.setdefault("reference_view_roles", list(reference_view_roles))
            generation_meta_json = json.dumps(meta, ensure_ascii=False) if meta else ""
            title = request.title.strip() or request.business_fields.product_name.strip() or template["name"]
            connection.execute(
                """INSERT INTO pod_customization_batches
                   (batch_id, workspace_id, owner_user_id, title, status, template_id, template_snapshot_id,
                    template_name, requested_count, initial_call_count, max_refill_calls, prompt_version,
                    prompt_snapshot, business_fields_json, listing_fields_json, creative_prompt,
                    composition_json, generation_layout, group_count, generation_meta_json,
                    art_direction_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (batch_id, workspace_id, owner_user_id, title[:120], request.template_id, snapshot["snapshot_id"],
                 snapshot["name"], request.count, initial_calls, max_refills, request.prompt_version,
                 prompt_snapshot, request.business_fields.model_dump_json(), request.listing_fields.model_dump_json(),
                 request.creative_prompt, composition_json,
                 request.generation_layout if column_layout else GENERATION_LAYOUT_LEGACY,
                 group_count, generation_meta_json, art_direction_json, now, now),
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_grid_results
                   (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                [
                    (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, style_index, variant_index, now, now)
                    for style_index in range(1, request.count + 1)
                    for variant_index in range(1, 5)
                ],
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_elements
                   (batch_id, style_index, elements_json, updated_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    (
                        batch_id,
                        style_index,
                        json.dumps(
                            assign_style_elements(
                                request.business_fields.style_keywords,
                                style_index,
                                batch_id,
                            ),
                            ensure_ascii=False,
                        ),
                        now,
                    )
                    for style_index in range(1, request.count + 1)
                ],
            )
            connection.execute(
                """INSERT INTO pod_customization_style_grid_batches (batch_id, created_at) VALUES (?, ?)""",
                (batch_id, now),
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_titles
                   (batch_id, style_index, status, created_at, updated_at)
                   VALUES (?, ?, 'queued', ?, ?)""",
                [(batch_id, style_index, now, now) for style_index in range(1, request.count + 1)],
            )
            if column_layout:
                self._insert_column_groups(
                    connection,
                    batch_id=batch_id,
                    workspace_id=workspace_id,
                    owner_user_id=owner_user_id,
                    style_count=request.count,
                    now=now,
                )
        return self.get_batch(batch_id, workspace_id, owner_user_id)

    @staticmethod
    def _insert_column_groups(
        connection: sqlite3.Connection,
        *,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        style_count: int,
        now: str,
    ) -> None:
        """为列式批次建 L2 组与「组 × 角色」的 sheet 行（初始全部 queued）。"""
        group_rows: list[tuple[Any, ...]] = []
        sheet_rows: list[tuple[Any, ...]] = []
        for group in plan_style_groups(style_count):
            group_id = uuid.uuid4().hex
            group_rows.append(
                (
                    group_id,
                    batch_id,
                    workspace_id,
                    owner_user_id,
                    group.group_index,
                    json.dumps(list(group.style_indices)),
                    GROUP_STATUS_QUEUED,
                    "",
                    0,
                    now,
                    now,
                )
            )
            for role in COLUMN_ROLES:
                sheet_rows.append(
                    (
                        uuid.uuid4().hex,
                        group_id,
                        batch_id,
                        role,
                        SHEET_STATUS_QUEUED,
                        "",
                        0,
                        "",
                        "",
                        now,
                        now,
                    )
                )
        connection.executemany(
            """INSERT INTO pod_customization_style_groups
               (group_id, batch_id, workspace_id, owner_user_id, group_index, style_indices_json,
                status, current_round, execution_epoch, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            group_rows,
        )
        connection.executemany(
            """INSERT INTO pod_customization_group_sheets
               (sheet_id, group_id, batch_id, role, status, grid_asset_id, attempt,
                error_message, prompt_snapshot, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            sheet_rows,
        )

    def list_compositions(
        self, workspace_id: str, owner_user_id: str, *, scope: str = "full"
    ) -> list[dict[str, Any]]:
        """列出该账号+工作区+模块（scope）的构图模板；生效的排最前，其余按更新时间倒序。"""

        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_compositions
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ?
                   ORDER BY is_active DESC, updated_at DESC, rowid DESC""",
                (workspace_id, owner_user_id, _composition_scope(scope)),
            ).fetchall()
        return [self._composition_record(dict(row)) for row in rows]

    def get_composition(
        self, workspace_id: str, owner_user_id: str, composition_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_compositions
                   WHERE workspace_id = ? AND owner_user_id = ? AND composition_id = ?""",
                (workspace_id, owner_user_id, composition_id),
            ).fetchone()
        return self._composition_record(dict(row)) if row is not None else None

    def get_active_composition(
        self, workspace_id: str, owner_user_id: str, *, scope: str = "full"
    ) -> dict[str, Any] | None:
        """读取该模块当前生效的那份构图模板；没有则返回 None（新建批次用它）。"""

        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_compositions
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ? AND is_active = 1
                   ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                (workspace_id, owner_user_id, _composition_scope(scope)),
            ).fetchone()
        return self._composition_record(dict(row)) if row is not None else None

    def create_composition(
        self,
        *,
        workspace_id: str,
        owner_user_id: str,
        composition_id: str,
        name: str,
        raw_input: str,
        panels: Mapping[str, Any],
        model: str,
        prompt_version: str,
        scope: str = "full",
        layout: str = "panel_v1",
    ) -> dict[str, Any]:
        """新增一份构图模板并设为生效（同一账号同一模块同时只有一份生效）。"""

        now = _now()
        scope_value = _composition_scope(scope)
        payload = json.dumps(_normalized_composition_panels(panels), ensure_ascii=False)
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_compositions SET is_active = 0
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ?""",
                (workspace_id, owner_user_id, scope_value),
            )
            connection.execute(
                """INSERT INTO pod_customization_compositions
                   (composition_id, workspace_id, owner_user_id, name, raw_input, panels_json,
                    model, prompt_version, is_active, scope, layout, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (
                    composition_id, workspace_id, owner_user_id, name, raw_input, payload,
                    model, prompt_version, scope_value, str(layout or "panel_v1"), now, now,
                ),
            )
        return self.get_composition(workspace_id, owner_user_id, composition_id)  # type: ignore[return-value]

    def update_composition_panels(
        self,
        workspace_id: str,
        owner_user_id: str,
        composition_id: str,
        *,
        panels: Mapping[str, Any],
        model: str,
        prompt_version: str,
    ) -> dict[str, Any] | None:
        """改动原记录的四格内容（用于「保存修改」，不新增模板）。"""

        payload = json.dumps(_normalized_composition_panels(panels), ensure_ascii=False)
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE pod_customization_compositions
                   SET panels_json = ?, model = ?, prompt_version = ?, updated_at = ?
                   WHERE workspace_id = ? AND owner_user_id = ? AND composition_id = ?""",
                (payload, model, prompt_version, _now(), workspace_id, owner_user_id, composition_id),
            )
            if cursor.rowcount == 0:
                return None
        return self.get_composition(workspace_id, owner_user_id, composition_id)

    def rename_composition(
        self, workspace_id: str, owner_user_id: str, composition_id: str, name: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE pod_customization_compositions SET name = ?, updated_at = ?
                   WHERE workspace_id = ? AND owner_user_id = ? AND composition_id = ?""",
                (name, _now(), workspace_id, owner_user_id, composition_id),
            )
            if cursor.rowcount == 0:
                return None
        return self.get_composition(workspace_id, owner_user_id, composition_id)

    def clear_active_compositions(
        self, workspace_id: str, owner_user_id: str, *, scope: str = "full"
    ) -> None:
        """清空该账号该模块的生效标记（用于「回退到系统默认模板」）。"""

        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_compositions SET is_active = 0
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ?""",
                (workspace_id, owner_user_id, _composition_scope(scope)),
            )

    def activate_composition(
        self, workspace_id: str, owner_user_id: str, composition_id: str, *, scope: str = "full"
    ) -> dict[str, Any] | None:
        now = _now()
        scope_value = _composition_scope(scope)
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_compositions SET is_active = 0
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ?""",
                (workspace_id, owner_user_id, scope_value),
            )
            updated = connection.execute(
                """UPDATE pod_customization_compositions SET is_active = 1, updated_at = ?
                   WHERE workspace_id = ? AND owner_user_id = ? AND scope = ?
                     AND composition_id = ?""",
                (now, workspace_id, owner_user_id, scope_value, composition_id),
            )
            if updated.rowcount == 0:
                return None
        return self.get_composition(workspace_id, owner_user_id, composition_id)

    def delete_composition(self, workspace_id: str, owner_user_id: str, composition_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """DELETE FROM pod_customization_compositions
                   WHERE workspace_id = ? AND owner_user_id = ? AND composition_id = ?""",
                (workspace_id, owner_user_id, composition_id),
            )
            return cursor.rowcount > 0

    @staticmethod
    def _composition_record(record: dict[str, Any]) -> dict[str, Any]:
        try:
            panels = json.loads(record.get("panels_json") or "{}")
        except (TypeError, ValueError):
            panels = {}
        record["panels"] = _normalized_composition_panels(panels)
        record["is_active"] = bool(record.get("is_active"))
        record["name"] = str(record.get("name") or "")
        return record

    def ensure_semi_placeholder(
        self,
        workspace_id: str,
        owner_user_id: str,
        asset: dict[str, Any],
    ) -> tuple[str, str, str]:
        """惰性创建半定制占位模板（不接模板、只满足 batches 模板列的 NOT NULL + FK）。

        ``deleted_at`` 非空使其不出现在 ``list_templates``（查询过滤 ``deleted_at = ''``），
        半定制 worker 分支也永不读取该图。幂等：已存在时直接返回既有三元组。
        """
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT version FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ?""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, workspace_id),
            ).fetchone()
            if row is not None:
                snapshot = connection.execute(
                    """SELECT snapshot_id, name FROM pod_customization_template_snapshots
                       WHERE template_id = ? AND version = ?""",
                    (SEMI_PLACEHOLDER_TEMPLATE_ID, row["version"]),
                ).fetchone()
                return (SEMI_PLACEHOLDER_TEMPLATE_ID, snapshot["snapshot_id"], snapshot["name"])
            snapshot_id = uuid.uuid4().hex
            connection.execute(
                """INSERT INTO pod_customization_templates
                   (template_id, workspace_id, owner_user_id, name, source, asset_id, width, height,
                    version, deleted_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'system', ?, ?, ?, 1, ?, ?, ?)""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, workspace_id, owner_user_id, SEMI_PLACEHOLDER_TEMPLATE_NAME,
                 asset["asset_id"], asset["width"], asset["height"], now, now, now),
            )
            connection.execute(
                """INSERT INTO pod_customization_template_snapshots
                   (snapshot_id, template_id, workspace_id, owner_user_id, version, name, source,
                    asset_id, width, height, created_at)
                   VALUES (?, ?, ?, ?, 1, ?, 'system', ?, ?, ?, ?)""",
                (snapshot_id, SEMI_PLACEHOLDER_TEMPLATE_ID, workspace_id, owner_user_id,
                 SEMI_PLACEHOLDER_TEMPLATE_NAME, asset["asset_id"], asset["width"], asset["height"], now),
            )
        return (SEMI_PLACEHOLDER_TEMPLATE_ID, snapshot_id, SEMI_PLACEHOLDER_TEMPLATE_NAME)

    def create_semi_batch(
        self,
        workspace_id: str,
        owner_user_id: str,
        request: SemiBatchCreate,
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """创建半定制批次：4 格 = 4 款，``requested_count`` 存组数（款数 / 4）。

        只写图片结果与元素分配，**不写 style_titles**；模板指向占位模板。
        """
        batch_id = str(batch_id or uuid.uuid4().hex)
        now = _now()
        groups = request.count // 4
        prompt_snapshot = build_semi_pattern_base(request.business_fields, request.creative_prompt)
        # 半定制没有「产品名」字段（纯图案），批次标题只取用户显式填写的 title。
        title = request.title.strip() or f"POD-SEMI-{batch_id[:8]}"
        with self._connect() as connection:
            placeholder = connection.execute(
                """SELECT version FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ?""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, workspace_id),
            ).fetchone()
            if placeholder is None:
                raise PodRepositoryError("POD 半定制占位模板不可用", 409)
            snapshot = connection.execute(
                """SELECT snapshot_id, name FROM pod_customization_template_snapshots
                   WHERE template_id = ? AND version = ?""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, placeholder["version"]),
            ).fetchone()
            connection.execute(
                """INSERT INTO pod_customization_batches
                   (batch_id, workspace_id, owner_user_id, title, status, template_id, template_snapshot_id,
                    template_name, requested_count, initial_call_count, max_refill_calls, prompt_version,
                    prompt_snapshot, business_fields_json, listing_fields_json, creative_prompt, mode, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 'semi', ?, ?)""",
                (batch_id, workspace_id, owner_user_id, title[:120], SEMI_PLACEHOLDER_TEMPLATE_ID,
                 snapshot["snapshot_id"], snapshot["name"], groups, groups, request.prompt_version,
                 prompt_snapshot, request.business_fields.model_dump_json(), "{}", request.creative_prompt, now, now),
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_grid_results
                   (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                [
                    (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, style_index, variant_index, now, now)
                    for style_index in range(1, groups + 1)
                    for variant_index in range(1, 5)
                ],
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_elements
                   (batch_id, style_index, elements_json, updated_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    (
                        batch_id,
                        # 半定制的元素分配按「款」而非按「组」：同组四格要生四份不同图案，
                        # 所以四格（款号 (group-1)*4+1 .. group*4）各自需要一套主打/辅主/点缀。
                        item_index,
                        json.dumps(
                            assign_style_elements(
                                request.business_fields.style_keywords,
                                item_index,
                                batch_id,
                            ),
                            ensure_ascii=False,
                        ),
                        now,
                    )
                    for item_index in range(1, request.count + 1)
                ],
            )
            connection.execute(
                """INSERT INTO pod_customization_style_grid_batches (batch_id, created_at) VALUES (?, ?)""",
                (batch_id, now),
            )
        return self.get_batch(batch_id, workspace_id, owner_user_id)

    def create_free_batch(
        self,
        workspace_id: str,
        owner_user_id: str,
        request: "FreeBatchCreate",
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """创建自由定制批次（阶段一）：只入队第 1 张。

        ``requested_count`` 固定 1（一个产品/一个款），图片张数由
        ``generation_meta_json.free_target_count`` 表达，避免影响导出的款循环。
        """
        batch_id = str(batch_id or uuid.uuid4().hex)
        now = _now()
        title = (
            request.title.strip()
            or request.business_fields.product_name.strip()
            or request.prompt.strip()[:120]
        )
        meta = {
            "image_model": request.image_model,
            "title_enabled": bool(request.title_enabled),
            "free_target_count": int(request.target_image_count),
            "free_stage": "initial",
            "free_prompt_version": "free-v1",
        }
        with self._connect() as connection:
            placeholder = connection.execute(
                """SELECT version FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ?""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, workspace_id),
            ).fetchone()
            if placeholder is None:
                raise PodRepositoryError("POD 自由定制占位模板不可用", 409)
            snapshot = connection.execute(
                """SELECT snapshot_id, name FROM pod_customization_template_snapshots
                   WHERE template_id = ? AND version = ?""",
                (SEMI_PLACEHOLDER_TEMPLATE_ID, placeholder["version"]),
            ).fetchone()
            connection.execute(
                """INSERT INTO pod_customization_batches
                   (batch_id, workspace_id, owner_user_id, title, status, template_id, template_snapshot_id,
                    template_name, requested_count, initial_call_count, max_refill_calls, prompt_version,
                    prompt_snapshot, business_fields_json, listing_fields_json, creative_prompt,
                    generation_meta_json, mode, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, 1, ?, 0, ?, ?, ?, '{}', ?, ?, 'free', ?, ?)""",
                (
                    batch_id,
                    workspace_id,
                    owner_user_id,
                    title[:120],
                    SEMI_PLACEHOLDER_TEMPLATE_ID,
                    snapshot["snapshot_id"],
                    snapshot["name"],
                    2,
                    "free-v1",
                    request.prompt,
                    request.business_fields.model_dump_json(),
                    request.prompt,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            connection.execute(
                """INSERT INTO pod_customization_style_grid_results
                   (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, 1, 'queued', ?, ?)""",
                (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, now, now),
            )
            connection.execute(
                """INSERT INTO pod_customization_free_panels
                   (batch_id, variant_index, prompt, reference_asset_ids_json, created_at, updated_at)
                   VALUES (?, 1, ?, ?, ?, ?)""",
                (
                    batch_id,
                    request.prompt,
                    json.dumps(list(request.reference_asset_ids), ensure_ascii=False),
                    now,
                    now,
                ),
            )
            # 标题等所有图出完再生成；关闭时也保留一行 failed，允许导出前手动填写。
            connection.execute(
                """INSERT INTO pod_customization_style_titles
                   (batch_id, style_index, status, error_message, created_at, updated_at)
                   VALUES (?, 1, ?, ?, ?, ?)""",
                (
                    batch_id,
                    "queued" if request.title_enabled else "failed",
                    "" if request.title_enabled else "未启用自动标题，请在导出前手动填写",
                    now,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO pod_customization_style_grid_batches (batch_id, created_at) VALUES (?, ?)",
                (batch_id, now),
            )
        return self.get_batch(batch_id, workspace_id, owner_user_id)

    def upsert_free_panel(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        variant_index: int,
        prompt: str,
        *,
        reference_asset_ids: Sequence[str] = (),
    ) -> None:
        """写入/覆盖某个槽位的提示词，并把该槽位重置为 queued。

        重生成时清空旧图与公网地址：用户选择的是「替换旧图」，旧图不再参与导出。
        """
        now = _now()
        variant = int(variant_index)
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT mode, generation_meta_json FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None or batch["mode"] != "free":
                raise PodRepositoryError("POD free batch not found", 404)
            refs_json = json.dumps(list(reference_asset_ids), ensure_ascii=False)
            connection.execute(
                """INSERT INTO pod_customization_free_panels
                   (batch_id, variant_index, prompt, reference_asset_ids_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(batch_id, variant_index) DO UPDATE SET
                     prompt = excluded.prompt,
                     reference_asset_ids_json = excluded.reference_asset_ids_json,
                     updated_at = excluded.updated_at""",
                (batch_id, variant, prompt, refs_json, now, now),
            )
            result = connection.execute(
                """SELECT result_id FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND style_index = 1 AND variant_index = ?""",
                (batch_id, variant),
            ).fetchone()
            if result is None:
                connection.execute(
                    """INSERT INTO pod_customization_style_grid_results
                       (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index,
                        status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 1, ?, 'queued', ?, ?)""",
                    (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, variant, now, now),
                )
            else:
                connection.execute(
                    """UPDATE pod_customization_style_grid_results
                       SET status = 'queued', pattern_asset_id = '', composite_asset_id = '',
                           pattern_fingerprint = '', scene_optimized = 0, error_message = '',
                           updated_at = ?
                       WHERE result_id = ?""",
                    (now, result["result_id"]),
                )
                connection.execute(
                    "DELETE FROM pod_customization_style_grid_publications WHERE result_id = ?",
                    (result["result_id"],),
                )
            try:
                meta = json.loads(batch["generation_meta_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            meta["free_stage"] = "panels"
            connection.execute(
                "UPDATE pod_customization_batches SET generation_meta_json = ?, updated_at = ? WHERE batch_id = ?",
                (json.dumps(meta, ensure_ascii=False), now, batch_id),
            )

    def list_free_panels(self, batch_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_free_panels
                   WHERE batch_id = ? ORDER BY variant_index""",
                (batch_id,),
            ).fetchall()
        panels: list[dict[str, Any]] = []
        for row in rows:
            panel = dict(row)
            try:
                refs = json.loads(panel.pop("reference_asset_ids_json", "[]") or "[]")
            except (TypeError, ValueError):
                refs = []
            panel["reference_asset_ids"] = refs if isinstance(refs, list) else []
            panels.append(panel)
        return panels

    def get_free_panel(self, batch_id: str, variant_index: int) -> dict[str, Any] | None:
        for panel in self.list_free_panels(batch_id):
            if int(panel["variant_index"]) == int(variant_index):
                return panel
        return None

    def fail_free_panel(
        self,
        batch: Mapping[str, Any],
        variant_index: int,
        error_message: str,
        *,
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, str(batch["batch_id"]), execution_epoch)
            connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND style_index = 1 AND variant_index = ?
                     AND status IN ('queued', 'generating_pattern', 'compositing')""",
                (_safe_error(error_message), now, batch["batch_id"], int(variant_index)),
            )

    def clear_free_downstream(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
    ) -> list[str]:
        """重做主图前清掉第 2~N 张衍生结果。

        删除结果行、公网发布地址与不再被引用的本地图片，并把已生成的标题一并作废
        （标题描述的是旧图，等所有槽位重新出齐后再生成）。返回需要调用方从磁盘删除的
        relative_path；用户填写的提示词保留在 pod_customization_free_panels。
        """
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT mode FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None or batch["mode"] != "free":
                raise PodRepositoryError("POD free batch not found", 404)
            rows = connection.execute(
                """SELECT result_id, pattern_asset_id, composite_asset_id
                   FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND style_index = 1 AND variant_index > 1""",
                (batch_id,),
            ).fetchall()
            if not rows:
                return []
            result_ids = [row["result_id"] for row in rows]
            placeholders = ",".join("?" for _ in result_ids)
            asset_ids = {
                value
                for row in rows
                for value in (row["pattern_asset_id"], row["composite_asset_id"])
                if value
            }
            connection.execute(
                f"DELETE FROM pod_customization_style_grid_publications WHERE result_id IN ({placeholders})",
                result_ids,
            )
            connection.execute(
                f"DELETE FROM pod_customization_style_grid_results WHERE result_id IN ({placeholders})",
                result_ids,
            )
            connection.execute(
                "DELETE FROM pod_customization_style_titles WHERE batch_id = ? AND style_index = 1",
                (batch_id,),
            )
            return self._delete_assets_and_collect_files(connection, asset_ids)

    def reopen_free_batch(self, batch_id: str) -> bool:
        """把已完成的自由批次重新置为 queued，供阶段二/单张重试重新入队。"""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'queued', error_message = '', finished_at = '', updated_at = ?,
                       last_progress_at = ?
                   WHERE batch_id = ? AND status IN ('completed', 'partial_failure', 'failed', 'cancelled')""",
                (now, now, batch_id),
            )
        return result.rowcount == 1

    def update_free_listing_fields(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        listing_fields: Mapping[str, Any],
    ) -> bool:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches SET listing_fields_json = ?, updated_at = ?
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? AND mode = 'free'""",
                (
                    json.dumps(dict(listing_fields), ensure_ascii=False),
                    now,
                    batch_id,
                    workspace_id,
                    owner_user_id,
                ),
            )
        return result.rowcount == 1

    def swap_free_panel_order(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        from_variant: int,
        to_variant: int,
    ) -> bool:
        """交换/移动两个槽位的图与提示词；返回是否命中源槽位。

        结果行、公网发布记录与逐张提示词都跟着图片走，保证换位后提示词仍是这张图的。
        """

        source = int(from_variant)
        target = int(to_variant)
        if source == target:
            return True
        temp = 99  # 唯一约束 (batch, style, variant) 需要一个中转值
        now = _now()
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT mode FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None or batch["mode"] != "free":
                raise PodRepositoryError("POD free batch not found", 404)
            rows = connection.execute(
                """SELECT result_id, variant_index FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND style_index = 1 AND variant_index IN (?, ?)""",
                (batch_id, source, target),
            ).fetchall()
            present = {int(row["variant_index"]) for row in rows}
            if source not in present:
                return False
            swap = target in present

            for table, key in (
                ("pod_customization_style_grid_results", "result_id"),
                ("pod_customization_free_panels", "variant_index"),
            ):
                if table.endswith("free_panels"):
                    connection.execute(
                        f"UPDATE {table} SET variant_index = ? WHERE batch_id = ? AND variant_index = ?",
                        (temp, batch_id, source),
                    )
                    if swap:
                        connection.execute(
                            f"UPDATE {table} SET variant_index = ? WHERE batch_id = ? AND variant_index = ?",
                            (source, batch_id, target),
                        )
                    connection.execute(
                        f"UPDATE {table} SET variant_index = ? WHERE batch_id = ? AND variant_index = ?",
                        (target, batch_id, temp),
                    )
                else:
                    connection.execute(
                        f"UPDATE {table} SET variant_index = ?, updated_at = ? WHERE batch_id = ? AND style_index = 1 AND variant_index = ?",
                        (temp, now, batch_id, source),
                    )
                    if swap:
                        connection.execute(
                            f"UPDATE {table} SET variant_index = ?, updated_at = ? WHERE batch_id = ? AND style_index = 1 AND variant_index = ?",
                            (source, now, batch_id, target),
                        )
                    connection.execute(
                        f"UPDATE {table} SET variant_index = ?, updated_at = ? WHERE batch_id = ? AND style_index = 1 AND variant_index = ?",
                        (target, now, batch_id, temp),
                    )

            # 公网发布角色按新槽位重标，导出/画廊展示一致。
            for row in rows:
                current = int(row["variant_index"])
                role_variant = target if current == source else source
                if not swap and current != source:
                    continue
                if 1 <= role_variant <= len(FREE_PANEL_ROLES):
                    connection.execute(
                        """UPDATE pod_customization_style_grid_publications
                           SET role = ?, updated_at = ? WHERE result_id = ?""",
                        (FREE_PANEL_ROLES[role_variant - 1], now, row["result_id"]),
                    )
        return True

    def set_free_result_composite(
        self,
        batch_id: str,
        variant_index: int,
        composite_asset_id: str,
        public_url: str,
    ) -> None:
        """更新自由定制某个槽位的成品资产与公网地址（尺寸卡重印/取消印图时复用）。"""

        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT results.result_id,
                          COALESCE(publications.role, '') AS role
                   FROM pod_customization_style_grid_results AS results
                   LEFT JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.style_index = 1
                     AND results.variant_index = ?""",
                (batch_id, int(variant_index)),
            ).fetchone()
            if row is None:
                return
            connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET composite_asset_id = ?, updated_at = ?
                   WHERE result_id = ?""",
                (composite_asset_id, now, row["result_id"]),
            )
            if public_url:
                connection.execute(
                    """INSERT INTO pod_customization_style_grid_publications
                       (result_id, role, public_url, updated_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(result_id) DO UPDATE SET
                         role = excluded.role, public_url = excluded.public_url,
                         updated_at = excluded.updated_at""",
                    (row["result_id"], row["role"] or "hero", public_url, now),
                )

    def find_replica_batch(
        self, workspace_id: str, owner_user_id: str, client_request_id: str
    ) -> dict[str, Any] | None:
        """按 ``client_request_id`` 查找复刻批次（actor/workspace 内唯一）。"""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT batch_id, request_hash FROM pod_customization_replica_batches
                   WHERE workspace_id = ? AND owner_user_id = ? AND client_request_id = ?""",
                (workspace_id, owner_user_id, client_request_id),
            ).fetchone()
        return dict(row) if row else None

    def create_replica_batch(
        self,
        workspace_id: str,
        owner_user_id: str,
        request: ReplicaBatchCreate,
        *,
        request_hash: str,
        batch_id: str | None = None,
        prompt_snapshot: str = "{}",
        plans: Mapping[int, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """创建复刻批次：父批次 mode=replica、requested_count=len(targets)。

        一个本地事务写入：内部锚点模板及快照（隐藏状态、不进用户模板库）、来源关联、
        全部目标快照（含款级冻结计划）、四宫格结果与标题占位。不生成用于原创设计的元素分配记录。
        计划与目标行同事务落库：中途崩溃也不会留下「有 analysis_id 却没有计划」的批次。
        并发重复提交由 (workspace_id, owner_user_id, client_request_id) 唯一约束兜底。
        """
        batch_id = str(batch_id or uuid.uuid4().hex)
        now = _now()
        first_target = request.targets[0]
        first_listing = first_target.listing_fields
        first_business = BusinessFields(
            product_name=first_target.product_name,
            product_category=first_listing.category_name,
        )
        title = (
            request.title.strip()
            or first_target.product_name.strip()
            or f"POD-REPLICA-{batch_id[:8]}"
        )
        try:
            with self._connect() as connection:
                existing = connection.execute(
                    """SELECT batch_id, request_hash FROM pod_customization_replica_batches
                       WHERE workspace_id = ? AND owner_user_id = ? AND client_request_id = ?""",
                    (workspace_id, owner_user_id, request.client_request_id),
                ).fetchone()
                if existing is not None:
                    if existing["request_hash"] == request_hash:
                        raise ReplicaBatchIdempotentReturn(existing["batch_id"])
                    raise PodRepositoryError("client_request_id 已用于不同的复刻请求", 409)
                source_asset = connection.execute(
                    """SELECT * FROM pod_customization_assets
                       WHERE asset_id = ? AND workspace_id = ?""",
                    (request.source_asset_id, workspace_id),
                ).fetchone()
                if source_asset is None:
                    raise PodRepositoryError("POD 复刻样图资产不存在", 404)
                target_rows: list[tuple[int, dict[str, Any], Any]] = []
                for index, target in enumerate(request.targets, start=1):
                    asset = connection.execute(
                        """SELECT * FROM pod_customization_assets
                           WHERE asset_id = ? AND workspace_id = ?""",
                        (target.target_asset_id, workspace_id),
                    ).fetchone()
                    if asset is None:
                        raise PodRepositoryError("POD 复刻目标资产不存在", 404)
                    target_rows.append((index, dict(asset), target))
                first_asset = target_rows[0][1]
                template_id = uuid.uuid4().hex
                snapshot_id = uuid.uuid4().hex
                connection.execute(
                    """INSERT INTO pod_customization_templates
                       (template_id, workspace_id, owner_user_id, name, source, asset_id, width, height,
                        version, deleted_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'system', ?, ?, ?, 1, ?, ?, ?)""",
                    (template_id, workspace_id, owner_user_id, REPLICA_INTERNAL_TEMPLATE_NAME,
                     first_asset["asset_id"], first_asset["width"], first_asset["height"], now, now, now),
                )
                connection.execute(
                    """INSERT INTO pod_customization_template_snapshots
                       (snapshot_id, template_id, workspace_id, owner_user_id, version, name, source,
                        asset_id, width, height, created_at)
                       VALUES (?, ?, ?, ?, 1, ?, 'system', ?, ?, ?, ?)""",
                    (snapshot_id, template_id, workspace_id, owner_user_id,
                     REPLICA_INTERNAL_TEMPLATE_NAME, first_asset["asset_id"],
                     first_asset["width"], first_asset["height"], now),
                )
                initial_calls = len(request.targets)
                connection.execute(
                    """INSERT INTO pod_customization_batches
                       (batch_id, workspace_id, owner_user_id, title, status, template_id, template_snapshot_id,
                        template_name, requested_count, initial_call_count, max_refill_calls, prompt_version,
                        prompt_snapshot, business_fields_json, listing_fields_json, creative_prompt, mode, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, '', 'replica', ?, ?)""",
                    (batch_id, workspace_id, owner_user_id, title[:120], template_id, snapshot_id,
                     REPLICA_INTERNAL_TEMPLATE_NAME, len(request.targets), initial_calls,
                     PATTERN_PROMPT_VERSION, prompt_snapshot or "{}", first_business.model_dump_json(),
                     first_listing.model_dump_json(), now, now),
                )
                connection.execute(
                    """INSERT INTO pod_customization_replica_batches
                       (batch_id, workspace_id, owner_user_id, source_asset_id, client_request_id, request_hash, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (batch_id, workspace_id, owner_user_id, request.source_asset_id,
                     request.client_request_id, request_hash, now),
                )
                plan_map = plans or {}
                connection.executemany(
                    """INSERT INTO pod_customization_replica_targets
                       (batch_id, style_index, asset_id, business_fields_json, listing_fields_json, created_at,
                        analysis_id, replica_plan_json, prompt_snapshot, capability_registry_version,
                        rule_version, template_version, compiler_version, generation_strategy, plan_fingerprint)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            batch_id,
                            style_index,
                            asset["asset_id"],
                            BusinessFields(
                                product_name=target.product_name,
                                product_category=target.listing_fields.category_name,
                            ).model_dump_json(),
                            target.listing_fields.model_dump_json(),
                            now,
                            str(plan_map.get(style_index, {}).get("analysis_id") or ""),
                            str(plan_map.get(style_index, {}).get("replica_plan_json") or ""),
                            str(plan_map.get(style_index, {}).get("prompt_snapshot") or ""),
                            str(plan_map.get(style_index, {}).get("capability_registry_version") or ""),
                            str(plan_map.get(style_index, {}).get("rule_version") or ""),
                            str(plan_map.get(style_index, {}).get("template_version") or ""),
                            str(plan_map.get(style_index, {}).get("compiler_version") or ""),
                            str(plan_map.get(style_index, {}).get("generation_strategy") or ""),
                            str(plan_map.get(style_index, {}).get("plan_fingerprint") or ""),
                        )
                        for style_index, asset, target in target_rows
                    ],
                )
                connection.execute(
                    """INSERT INTO pod_customization_style_grid_batches (batch_id, created_at) VALUES (?, ?)""",
                    (batch_id, now),
                )
                connection.executemany(
                    """INSERT INTO pod_customization_style_grid_results
                       (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index, status,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                    [
                        (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, style_index, variant_index, now, now)
                        for style_index in range(1, len(request.targets) + 1)
                        for variant_index in range(1, 5)
                    ],
                )
                connection.executemany(
                    """INSERT INTO pod_customization_style_titles
                       (batch_id, style_index, status, created_at, updated_at)
                       VALUES (?, ?, 'queued', ?, ?)""",
                    [
                        (batch_id, style_index, now, now)
                        for style_index in range(1, len(request.targets) + 1)
                    ],
                )
        except sqlite3.IntegrityError:
            existing = self.find_replica_batch(workspace_id, owner_user_id, request.client_request_id)
            if existing is not None and existing["request_hash"] == request_hash:
                raise ReplicaBatchIdempotentReturn(existing["batch_id"]) from None
            raise PodRepositoryError("client_request_id 已用于不同的复刻请求", 409) from None
        return self.get_batch(batch_id, workspace_id, owner_user_id)

    def create_fission_analysis(
        self,
        *,
        analysis_id: str,
        workspace_id: str,
        owner_user_id: str,
        source_asset_id: str,
        target_asset_id: str,
        status: str,
        source_spec: Mapping[str, Any] | None = None,
        target_spec: Mapping[str, Any] | None = None,
        user_summary: Mapping[str, Any] | None = None,
        raw_response: Mapping[str, Any] | None = None,
        candidate_payload: Mapping[str, Any] | None = None,
        plans: Sequence[Mapping[str, Any]] = (),
        plan_prompt_version: str = "",
        model_version: str = "",
        schema_version: str = "",
        capability_version: int = 0,
        rule_version: int = 0,
        error_code: str = "",
    ) -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_fission_analyses
                   (analysis_id, workspace_id, owner_user_id, source_asset_id, target_asset_id, status,
                    source_spec_json, target_spec_json, user_summary_json, raw_response_json,
                    candidate_payload_json, plans_json, plan_prompt_version, model_version, schema_version,
                    capability_registry_version, rule_registry_version, error_code, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    analysis_id, workspace_id, owner_user_id, source_asset_id, target_asset_id, status,
                    json.dumps(source_spec or {}, ensure_ascii=False),
                    json.dumps(target_spec or {}, ensure_ascii=False),
                    json.dumps(user_summary or {}, ensure_ascii=False),
                    json.dumps(raw_response or {}, ensure_ascii=False),
                    json.dumps(candidate_payload or {}, ensure_ascii=False),
                    json.dumps(list(plans), ensure_ascii=False),
                    plan_prompt_version,
                    model_version, schema_version, int(capability_version), int(rule_version),
                    _safe_error(error_code)[:100], now, now,
                ),
            )

    def get_fission_analysis_for_actor(
        self, analysis_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_fission_analyses
                   WHERE analysis_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (analysis_id, workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD fission analysis not found", 404)
        result = dict(row)
        for key in ("source_spec", "target_spec", "user_summary", "raw_response", "candidate_payload"):
            result[key] = json.loads(result.pop(f"{key}_json", "{}") or "{}")
        result["plans"] = json.loads(result.pop("plans_json", "[]") or "[]")
        return result

    def create_fission_batch(
        self,
        *,
        workspace_id: str,
        owner_user_id: str,
        analysis_id: str,
        client_request_id: str,
        request_hash: str,
        requested_count: int,
        listing_fields: Mapping[str, Any],
        plans: Sequence[Mapping[str, Any]],
        composition: Mapping[str, Any] | None = None,
        prompt_version: str = "",
        panel_prompt_version: str = "",
        title: str = "",
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Freeze a fission batch from the N AI plans (no registry publication)."""
        if isinstance(requested_count, bool) or not MIN_FISSION_STYLES <= int(requested_count) <= MAX_FISSION_STYLES:
            raise ValueError(f"requested_count must be between {MIN_FISSION_STYLES} and {MAX_FISSION_STYLES}")
        if len(plans) != int(requested_count):
            raise ValueError("plans must contain exactly one frozen plan for every requested style")
        batch_id = str(batch_id or uuid.uuid4().hex)
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT batch_id, request_hash FROM pod_customization_fission_batches "
                "WHERE workspace_id = ? AND owner_user_id = ? AND client_request_id = ?",
                (workspace_id, owner_user_id, client_request_id),
            ).fetchone()
            if existing is not None:
                if str(existing["request_hash"]) == request_hash:
                    connection.commit()
                    return self.get_batch(batch_id=existing["batch_id"], workspace_id=workspace_id, owner_user_id=owner_user_id)
                raise PodRepositoryError("client_request_id 已用于不同的裂变请求", 409)
            analysis = connection.execute(
                "SELECT * FROM pod_customization_fission_analyses WHERE analysis_id = ? "
                "AND workspace_id = ? AND owner_user_id = ?",
                (analysis_id, workspace_id, owner_user_id),
            ).fetchone()
            if analysis is None:
                raise PodRepositoryError("POD fission analysis not found", 404)
            if str(analysis["status"]) != "succeeded":
                raise PodRepositoryError("failed fission analysis cannot create a batch", 409)

            target_asset_id = str(analysis["target_asset_id"])
            asset = connection.execute(
                "SELECT * FROM pod_customization_assets WHERE asset_id = ? AND workspace_id = ?",
                (target_asset_id, workspace_id),
            ).fetchone()
            if asset is None:
                raise PodRepositoryError("fission target asset not found", 404)
            template_id = uuid.uuid4().hex
            snapshot_id = uuid.uuid4().hex
            internal_name = "爆款裂变内部模板"
            connection.execute(
                """INSERT INTO pod_customization_templates
                   (template_id, workspace_id, owner_user_id, name, source, asset_id, width, height,
                    version, deleted_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'system', ?, ?, ?, 1, ?, ?, ?)""",
                (template_id, workspace_id, owner_user_id, internal_name, target_asset_id,
                 asset["width"], asset["height"], now, now, now),
            )
            connection.execute(
                """INSERT INTO pod_customization_template_snapshots
                   (snapshot_id, template_id, workspace_id, owner_user_id, version, name, source,
                    asset_id, width, height, created_at)
                   VALUES (?, ?, ?, ?, 1, ?, 'system', ?, ?, ?, ?)""",
                (snapshot_id, template_id, workspace_id, owner_user_id, internal_name,
                 target_asset_id, asset["width"], asset["height"], now),
            )
            listing_json = json.dumps(dict(listing_fields), ensure_ascii=False)
            target_spec = json.loads(analysis["target_spec_json"] or "{}")
            product_name = str(target_spec.get("product_name") or "")
            product_category = str(listing_fields.get("category_name") or target_spec.get("product_type") or "")
            business_json = json.dumps(
                {"product_name": product_name, "product_category": product_category}, ensure_ascii=False
            )
            batch_title = str(title or f"POD-FISSION-{batch_id[:8]}")[:120]
            connection.execute(
                """INSERT INTO pod_customization_batches
                   (batch_id, workspace_id, owner_user_id, title, status, template_id, template_snapshot_id,
                    template_name, requested_count, initial_call_count, max_refill_calls, prompt_version,
                    prompt_snapshot, business_fields_json, listing_fields_json, creative_prompt, mode, composition_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, '', 'fission', ?, ?, ?)""",
                (batch_id, workspace_id, owner_user_id, batch_title, template_id, snapshot_id, internal_name,
                 int(requested_count), int(requested_count), prompt_version, "", business_json, listing_json,
                 json.dumps(dict(composition or {}), ensure_ascii=False), now, now),
            )
            connection.execute(
                """INSERT INTO pod_customization_fission_batches
                   (batch_id, workspace_id, owner_user_id, analysis_id, client_request_id, request_hash,
                    requested_count, listing_fields_json, composition_json, capability_registry_version,
                    rule_registry_version, prompt_version, compiler_version, generation_strategy,
                    panel_prompt_version, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '', 'independent_panels', ?, 'queued', ?, ?)""",
                (batch_id, workspace_id, owner_user_id, analysis_id, client_request_id, request_hash,
                 int(requested_count), listing_json, json.dumps(dict(composition or {}), ensure_ascii=False),
                 prompt_version, panel_prompt_version, now, now),
            )
            variant_rows: list[tuple[Any, ...]] = []
            for style_index, plan in enumerate(plans, start=1):
                item = dict(plan)
                fingerprint = str(item.get("combination_fingerprint") or f"{batch_id}:{style_index}")
                variant_rows.append(
                    (uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, style_index,
                     json.dumps(item, ensure_ascii=False), fingerprint, str(item.get("main_prompt") or ""),
                     now, now)
                )
            connection.executemany(
                """INSERT INTO pod_customization_fission_variants
                   (variant_id, batch_id, workspace_id, owner_user_id, style_index, variant_plan_json,
                    combination_fingerprint, prompt_snapshot, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                variant_rows,
            )
            connection.execute(
                "INSERT INTO pod_customization_style_grid_batches (batch_id, created_at) VALUES (?, ?)",
                (batch_id, now),
            )
            connection.executemany(
                """INSERT INTO pod_customization_style_grid_results
                   (result_id, batch_id, workspace_id, owner_user_id, style_index, variant_index, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                [(uuid.uuid4().hex, batch_id, workspace_id, owner_user_id, index, variant, now, now)
                 for index in range(1, int(requested_count) + 1) for variant in range(1, 5)],
            )
            connection.executemany(
                "INSERT INTO pod_customization_style_titles (batch_id, style_index, status, created_at, updated_at) VALUES (?, ?, 'queued', ?, ?)",
                [(batch_id, index, now, now) for index in range(1, int(requested_count) + 1)],
            )
        return self.get_batch(batch_id, workspace_id, owner_user_id)

    def find_fission_batch(
        self, workspace_id: str, owner_user_id: str, client_request_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT batch_id, request_hash FROM pod_customization_fission_batches "
                "WHERE workspace_id = ? AND owner_user_id = ? AND client_request_id = ?",
                (workspace_id, owner_user_id, client_request_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_fission_batch(
        self, batch_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT fission.*, batches.status AS public_status, batches.title, batches.prompt_snapshot "
                "FROM pod_customization_fission_batches AS fission "
                "JOIN pod_customization_batches AS batches ON batches.batch_id = fission.batch_id "
                "WHERE fission.batch_id = ? AND fission.workspace_id = ? AND fission.owner_user_id = ?",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if row is None:
                raise PodRepositoryError("POD fission batch not found", 404)
            variants = connection.execute(
                "SELECT * FROM pod_customization_fission_variants "
                "WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? ORDER BY style_index",
                (batch_id, workspace_id, owner_user_id),
            ).fetchall()
        result = dict(row)
        for key in ("listing_fields", "composition"):
            result[key] = json.loads(result.pop(f"{key}_json", "{}") or "{}")
        decoded_variants: list[dict[str, Any]] = []
        for variant in variants:
            item = dict(variant)
            item["variant_plan"] = json.loads(item.pop("variant_plan_json", "{}") or "{}")
            item["panel_asset_ids"] = json.loads(item.pop("panel_asset_ids_json", "{}") or "{}")
            item["public_urls"] = json.loads(item.pop("public_urls_json", "{}") or "{}")
            decoded_variants.append(item)
        result["variants"] = decoded_variants
        result["mode"] = "fission"
        return result

    def list_fission_batches(
        self, workspace_id: str, owner_user_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT batch_id FROM pod_customization_fission_batches "
                "WHERE workspace_id = ? AND owner_user_id = ? ORDER BY created_at DESC, batch_id DESC LIMIT ?",
                (workspace_id, owner_user_id, max(1, min(int(limit), 100))),
            ).fetchall()
        return [self.get_fission_batch(row["batch_id"], workspace_id, owner_user_id) for row in rows]

    def get_fission_variant(
        self, batch_id: str, style_index: int, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM pod_customization_fission_variants "
                "WHERE batch_id = ? AND style_index = ? AND workspace_id = ? AND owner_user_id = ?",
                (batch_id, int(style_index), workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD fission variant not found", 404)
        result = dict(row)
        result["variant_plan"] = json.loads(result.pop("variant_plan_json", "{}") or "{}")
        result["panel_asset_ids"] = json.loads(result.pop("panel_asset_ids_json", "{}") or "{}")
        result["public_urls"] = json.loads(result.pop("public_urls_json", "{}") or "{}")
        return result

    def create_replica_transfer_plan(
        self,
        *,
        plan_id: str,
        workspace_id: str,
        owner_user_id: str,
        source_asset_id: str,
        target_asset_id: str,
        prompt_version: str,
        model: str,
        reference_order: str,
        main_prompt: str,
    ) -> None:
        """写入一个 A/B 对的图案迁移方案（主图提示词）。

        唯一键命中时刷新提示词正文并清空手动编辑时间，保留最早的 ``plan_id``；
        调用方写入后按唯一键读回，拿到权威记录（并发提交不会产生两条同键方案）。
        """
        prompt = str(main_prompt or "").strip()
        if not prompt:
            raise PodRepositoryError("复刻主图提示词不能为空", 400)
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_replica_transfer_plans
                   (plan_id, workspace_id, owner_user_id, source_asset_id, target_asset_id,
                    prompt_version, model, reference_order, main_prompt, edited_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                   ON CONFLICT (workspace_id, owner_user_id, source_asset_id, target_asset_id,
                                prompt_version, model, reference_order)
                   DO UPDATE SET main_prompt = excluded.main_prompt, edited_at = ''""",
                (plan_id, workspace_id, owner_user_id, source_asset_id, target_asset_id,
                 prompt_version, model, reference_order, prompt, now),
            )

    def update_replica_transfer_plan_prompt(
        self,
        plan_id: str,
        workspace_id: str,
        owner_user_id: str,
        main_prompt: str,
    ) -> None:
        """保存用户手动编辑的方案正文；不存在或不属于该用户一律 404。"""
        prompt = str(main_prompt or "").strip()
        if not prompt:
            raise PodRepositoryError("复刻主图提示词不能为空", 400)
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE pod_customization_replica_transfer_plans
                   SET main_prompt = ?, edited_at = ?
                   WHERE plan_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (prompt, _now(), plan_id, workspace_id, owner_user_id),
            )
        if cursor.rowcount == 0:
            raise PodRepositoryError("POD 复刻方案不存在", 404)

    def find_replica_transfer_plan(
        self,
        workspace_id: str,
        owner_user_id: str,
        source_asset_id: str,
        target_asset_id: str,
        prompt_version: str,
        model: str,
        reference_order: str,
    ) -> dict[str, Any] | None:
        """按唯一键读取图案迁移方案；只在本用户自己的记录里找，跨用户绝不复用。"""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_replica_transfer_plans
                   WHERE workspace_id = ? AND owner_user_id = ? AND source_asset_id = ?
                     AND target_asset_id = ? AND prompt_version = ? AND model = ?
                     AND reference_order = ?""",
                (workspace_id, owner_user_id, source_asset_id, target_asset_id,
                 prompt_version, model, reference_order),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_replica_transfer_plan(
        self, plan_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        """按归属读取图案迁移方案；不存在或不属于该用户一律 404。"""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_replica_transfer_plans
                   WHERE plan_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (plan_id, workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD 复刻方案不存在", 404)
        return dict(row)

    def preflight_batch(self, workspace_id: str, owner_user_id: str, request: BatchCreate) -> None:
        """Validate all stable local prerequisites before remote points are frozen."""
        del owner_user_id
        with self._connect() as connection:
            template = connection.execute(
                """SELECT template_id, version
                   FROM pod_customization_templates
                   WHERE template_id = ? AND workspace_id = ? AND deleted_at = ''""",
                (request.template_id, workspace_id),
            ).fetchone()
            if template is None:
                raise PodRepositoryError("POD template not found", 404)
            snapshot = connection.execute(
                """SELECT 1 FROM pod_customization_template_snapshots
                   WHERE template_id = ? AND workspace_id = ? AND version = ?""",
                (request.template_id, workspace_id, template["version"]),
            ).fetchone()
            if snapshot is None:
                raise PodRepositoryError("POD template snapshot is unavailable", 409)

    def get_batch(self, batch_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT * FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            snapshot = connection.execute(
                """SELECT * FROM pod_customization_template_snapshots
                   WHERE snapshot_id = ? AND workspace_id = ?""",
                (batch["template_snapshot_id"], workspace_id),
            ).fetchone()
            style_grid = connection.execute(
                "SELECT 1 FROM pod_customization_style_grid_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone() is not None
            items = connection.execute(
                """SELECT results.result_id AS item_id,
                          ((results.style_index - 1) * 4 + results.variant_index) AS item_index,
                          results.style_index, results.variant_index, results.status,
                          results.pattern_asset_id, results.composite_asset_id,
                          results.pattern_fingerprint, results.scene_optimized, results.error_message,
                          results.created_at, results.updated_at,
                          COALESCE(publications.role, '') AS role,
                          COALESCE(publications.public_url, '') AS public_url
                   FROM pod_customization_style_grid_results AS results
                   LEFT JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.workspace_id = ? AND results.owner_user_id = ?
                   ORDER BY results.style_index, results.variant_index"""
                if style_grid else
                """SELECT *, item_index AS style_index, 1 AS variant_index FROM pod_customization_batch_items
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? ORDER BY item_index""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchall()
            title_rows = connection.execute(
                """SELECT titles.*,
                          CASE WHEN titles.status = 'completed'
                            AND EXISTS (
                              SELECT 1 FROM pod_customization_style_copy AS copies
                              WHERE copies.batch_id = titles.batch_id
                                AND copies.style_index = titles.style_index
                                AND TRIM(copies.title) <> ''
                                AND TRIM(copies.english_title) <> ''
                                AND TRIM(copies.description) <> ''
                            ) AND
                            (SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                             INNER JOIN pod_customization_style_grid_publications AS publications
                               ON publications.result_id = results.result_id
                             WHERE results.batch_id = titles.batch_id
                               AND results.style_index = titles.style_index
                               AND results.status = 'completed'
                               AND publications.public_url <> ''
                               AND (
                                 (SELECT mode FROM pod_customization_batches
                                  WHERE batch_id = titles.batch_id) <> 'free'
                                 OR results.variant_index BETWEEN 1 AND 4
                               )) = 4
                          THEN 1 ELSE 0 END AS listing_ready
                   FROM pod_customization_style_titles AS titles
                   WHERE titles.batch_id = ? ORDER BY titles.style_index""",
                (batch_id,),
            ).fetchall()
            fission_source: dict[str, Any] | None = None
            fission_target: dict[str, Any] | None = None
            fission_variants: list[dict[str, Any]] = []
            fission_meta: sqlite3.Row | None = None
            if batch["mode"] == "fission":
                fission_meta = connection.execute(
                    "SELECT * FROM pod_customization_fission_batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if fission_meta is not None:
                    analysis = connection.execute(
                        "SELECT source_asset_id, target_asset_id FROM pod_customization_fission_analyses WHERE analysis_id = ?",
                        (fission_meta["analysis_id"],),
                    ).fetchone()
                    if analysis is not None:
                        for key, asset_id in (("source", analysis["source_asset_id"]), ("target", analysis["target_asset_id"])):
                            asset = connection.execute(
                                "SELECT * FROM pod_customization_assets WHERE asset_id = ?",
                                (asset_id,),
                            ).fetchone()
                            if key == "source":
                                fission_source = dict(asset) if asset else None
                            else:
                                fission_target = dict(asset) if asset else None
                    variant_rows = connection.execute(
                        "SELECT * FROM pod_customization_fission_variants WHERE batch_id = ? ORDER BY style_index",
                        (batch_id,),
                    ).fetchall()
                    for variant in variant_rows:
                        item = dict(variant)
                        item["variant_plan"] = json.loads(item.pop("variant_plan_json", "{}") or "{}")
                        item["panel_asset_ids"] = json.loads(item.pop("panel_asset_ids_json", "{}") or "{}")
                        item["public_urls"] = json.loads(item.pop("public_urls_json", "{}") or "{}")
                        fission_variants.append(item)
            selection_rows = connection.execute(
                """SELECT style_index, selected
                   FROM pod_customization_style_export_selection
                   WHERE batch_id = ?""",
                (batch_id,),
            ).fetchall()
            element_rows = connection.execute(
                """SELECT style_index, elements_json
                   FROM pod_customization_style_elements
                   WHERE batch_id = ?""",
                (batch_id,),
            ).fetchall()
            free_panel_rows: list[sqlite3.Row] = []
            if batch["mode"] == "free":
                free_panel_rows = connection.execute(
                    """SELECT * FROM pod_customization_free_panels
                       WHERE batch_id = ? ORDER BY variant_index""",
                    (batch_id,),
                ).fetchall()
            group_rows: list[sqlite3.Row] = []
            sheet_rows: list[sqlite3.Row] = []
            if str(batch["generation_layout"] or "") == GENERATION_LAYOUT_COLUMN:
                group_rows = connection.execute(
                    """SELECT * FROM pod_customization_style_groups
                       WHERE batch_id = ? ORDER BY group_index""",
                    (batch_id,),
                ).fetchall()
                sheet_rows = connection.execute(
                    """SELECT * FROM pod_customization_group_sheets
                       WHERE batch_id = ? ORDER BY rowid""",
                    (batch_id,),
                ).fetchall()
            replica_source: dict[str, Any] | None = None
            replica_targets: list[dict[str, Any]] = []
            if batch["mode"] == "replica":
                replica_row = connection.execute(
                    """SELECT source_asset_id FROM pod_customization_replica_batches
                       WHERE batch_id = ?""",
                    (batch_id,),
                ).fetchone()
                if replica_row is not None:
                    source_asset = connection.execute(
                        """SELECT * FROM pod_customization_assets WHERE asset_id = ?""",
                        (replica_row["source_asset_id"],),
                    ).fetchone()
                    replica_source = dict(source_asset) if source_asset else None
                target_rows = connection.execute(
                    """SELECT * FROM pod_customization_replica_targets
                       WHERE batch_id = ? ORDER BY style_index""",
                    (batch_id,),
                ).fetchall()
                for row in target_rows:
                    asset = connection.execute(
                        """SELECT * FROM pod_customization_assets WHERE asset_id = ?""",
                        (row["asset_id"],),
                    ).fetchone()
                    listing_fields = json.loads(row["listing_fields_json"])
                    if isinstance(listing_fields, dict):
                        listing_fields.setdefault("title_mode", "long")
                    replica_targets.append(
                        {
                            "style_index": int(row["style_index"]),
                            "asset_id": row["asset_id"],
                            "asset": dict(asset) if asset else None,
                            "business_fields": json.loads(row["business_fields_json"]),
                            "listing_fields": listing_fields,
                            # 识图主流程的款级冻结数据（旧批次留空）。
                            "analysis_id": str(row["analysis_id"] or ""),
                            "replica_plan_json": str(row["replica_plan_json"] or ""),
                            "prompt_snapshot": str(row["prompt_snapshot"] or ""),
                            "capability_registry_version": str(row["capability_registry_version"] or ""),
                            "rule_version": str(row["rule_version"] or ""),
                            "template_version": str(row["template_version"] or ""),
                            "compiler_version": str(row["compiler_version"] or ""),
                            "generation_strategy": str(row["generation_strategy"] or ""),
                        }
                    )
        result = dict(batch)
        result["business_fields"] = json.loads(result.pop("business_fields_json"))
        result["listing_fields"] = json.loads(result.pop("listing_fields_json"))
        if isinstance(result["listing_fields"], dict):
            result["listing_fields"].setdefault("title_mode", "long")
        result["template"] = dict(snapshot) if snapshot else None
        result["items"] = [dict(item) for item in items]
        result["style_grid"] = style_grid
        result["style_elements"] = {
            int(row["style_index"]): json.loads(row["elements_json"])
            for row in element_rows
        }
        result["free_panels"] = []
        for row in free_panel_rows:
            panel = dict(row)
            try:
                refs = json.loads(panel.pop("reference_asset_ids_json", "[]") or "[]")
            except (TypeError, ValueError):
                refs = []
            panel["reference_asset_ids"] = refs if isinstance(refs, list) else []
            result["free_panels"].append(panel)
        # 列式生成（两级批次）：L2 组与「组 × 角色」执行状态。legacy 批次为空列表。
        result["generation_layout"] = str(
            result.get("generation_layout") or GENERATION_LAYOUT_LEGACY
        )
        result["art_direction"] = json.loads(result.get("art_direction_json") or "{}")
        result["generation_meta"] = json.loads(result.get("generation_meta_json") or "{}")
        result["style_groups"] = [
            {
                "group_id": row["group_id"],
                "group_index": int(row["group_index"]),
                "style_indices": json.loads(row["style_indices_json"] or "[]"),
                "status": row["status"],
                "current_round": row["current_round"],
                "execution_epoch": int(row["execution_epoch"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in group_rows
        ]
        result["group_sheets"] = [
            {
                "sheet_id": row["sheet_id"],
                "group_id": row["group_id"],
                "role": row["role"],
                "status": row["status"],
                "grid_asset_id": row["grid_asset_id"],
                "attempt": int(row["attempt"]),
                "error_message": row["error_message"],
                "prompt_snapshot": row["prompt_snapshot"],
                "updated_at": row["updated_at"],
            }
            for row in sheet_rows
        ]
        if replica_source is not None or replica_targets:
            result["replica_source"] = replica_source
            result["replica_targets"] = replica_targets
            result["replica_targets_by_index"] = {
                target["style_index"]: target for target in replica_targets
            }
        result["style_titles"] = [self._decode_title_row(row) for row in title_rows]
        if batch["mode"] == "fission":
            result["fission_source"] = fission_source
            result["fission_target"] = fission_target
            result["fission_variants"] = fission_variants
            result["capability_registry_version"] = int(fission_meta["capability_registry_version"] if fission_meta else 0)
            result["rule_registry_version"] = int(fission_meta["rule_registry_version"] if fission_meta else 0)
            result["fission_analysis_id"] = str(fission_meta["analysis_id"] if fission_meta else "")
            result["fission_generation_strategy"] = str(
                (fission_meta["generation_strategy"] if fission_meta else "") or "grid"
            )
            result["fission_panel_prompt_version"] = str(
                (fission_meta["panel_prompt_version"] if fission_meta else "") or ""
            )
            # Execution remains owned by the shared POD worker. Project its live
            # state here instead of exposing the immutable variant row defaults.
            titles_by_index = {int(row["style_index"]): row for row in result["style_titles"]}
            for variant in fission_variants:
                style_index = int(variant["style_index"])
                panels = [row for row in result["items"] if int(row["style_index"]) == style_index]
                panel_statuses = {row["status"] for row in panels}
                if len(panels) == 4 and all(row["status"] == "completed" and row["public_url"] for row in panels):
                    variant["image_status"] = "completed"
                elif "failed" in panel_statuses:
                    variant["image_status"] = "failed"
                elif panel_statuses.intersection({"running", "processing", "completed"}):
                    variant["image_status"] = "running"
                else:
                    variant["image_status"] = next(iter(panel_statuses), "queued")
                variant["title_status"] = titles_by_index.get(style_index, {}).get("status", "queued")
                variant["spec_card_status"] = variant["image_status"]
                variant["panel_asset_ids"] = {str(row["variant_index"]): row["composite_asset_id"] for row in panels}
                variant["public_urls"] = {str(row["variant_index"]): row["public_url"] for row in panels}
                variant["error_message"] = next((row["error_message"] for row in panels if row["error_message"]), "")
            statuses = [str(row.get("image_status") or "queued") for row in fission_variants]
            if fission_variants and all(status == "completed" for status in statuses) and all(
                row.get("listing_ready") for row in titles_by_index.values()
            ) and len(titles_by_index) == len(fission_variants):
                result["fission_status"] = "completed"
            elif any(status == "completed" for status in statuses):
                result["fission_status"] = "partial"
            elif any(status == "failed" for status in statuses):
                result["fission_status"] = "failed"
            else:
                result["fission_status"] = "queued"
        result["style_export_selections"] = {
            int(row["style_index"]): bool(row["selected"])
            for row in selection_rows
        }
        for title in result["style_titles"]:
            title["export_selected"] = bool(title["listing_ready"]) and result[
                "style_export_selections"
            ].get(
                int(title["style_index"]), True
            )
        listing_ready_by_style = {
            int(title["style_index"]): bool(title["listing_ready"])
            for title in result["style_titles"]
        }
        for item in result["items"]:
            style_index = int(item["style_index"])
            item["export_selected"] = listing_ready_by_style.get(
                style_index, False
            ) and result["style_export_selections"].get(
                style_index, True
            )
        result["title_completed_count"] = sum(row["status"] == "completed" for row in result["style_titles"])
        result["title_failed_count"] = sum(row["status"] == "failed" for row in result["style_titles"])
        result["listing_ready_count"] = sum(bool(row["listing_ready"]) for row in result["style_titles"])
        return result

    def get_style_copies(
        self, batch_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[int, dict[str, str]]:
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT 1 FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            rows = connection.execute(
                """SELECT copies.style_index, copies.title, copies.english_title,
                          copies.description, COALESCE(titles.source, 'ai') AS source
                   FROM pod_customization_style_copy AS copies
                   LEFT JOIN pod_customization_style_titles AS titles
                     ON titles.batch_id = copies.batch_id
                    AND titles.style_index = copies.style_index
                   WHERE copies.batch_id = ? ORDER BY copies.style_index""",
                (batch_id,),
            ).fetchall()
        return {
            int(row["style_index"]): {
                "title": row["title"],
                "english_title": row["english_title"],
                "description": row["description"],
                "source": row["source"],
            }
            for row in rows
        }

    def upsert_style_copy(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        style_index: int,
        *,
        title: str,
        english_title: str,
        description: str,
    ) -> dict[str, str]:
        values = self._style_copy_values(title, english_title, description)
        now = _now()
        with self._connect() as connection:
            self._require_owned_style(connection, batch_id, workspace_id, owner_user_id, style_index)
            self._upsert_style_copy_record(
                connection, batch_id, style_index, values=values, now=now
            )
        return values

    def upsert_style_export_selection(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        style_index: int,
        *,
        selected: bool,
    ) -> bool:
        if not isinstance(selected, bool):
            raise ValueError("selected must be a boolean")
        with self._connect() as connection:
            self._require_owned_listing_ready_style(
                connection, batch_id, workspace_id, owner_user_id, style_index
            )
            connection.execute(
                """INSERT INTO pod_customization_style_export_selection
                   (batch_id, style_index, selected, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(batch_id, style_index) DO UPDATE SET
                     selected = excluded.selected,
                     updated_at = excluded.updated_at""",
                (batch_id, style_index, int(selected), _now()),
            )
        return selected

    @staticmethod
    def _style_copy_values(title: Any, english_title: Any, description: Any) -> dict[str, str]:
        values = {
            "title": title.strip() if isinstance(title, str) else "",
            "english_title": english_title.strip() if isinstance(english_title, str) else "",
            "description": description.strip() if isinstance(description, str) else "",
        }
        if not all(values.values()):
            raise ValueError("title, english_title, and description are required")
        return values

    @staticmethod
    def _require_owned_style(
        connection: sqlite3.Connection,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        style_index: int,
    ) -> None:
        batch = connection.execute(
            """SELECT requested_count FROM pod_customization_batches
               WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
            (batch_id, workspace_id, owner_user_id),
        ).fetchone()
        if batch is None:
            raise PodRepositoryError("POD batch not found", 404)
        if (
            isinstance(style_index, bool)
            or not isinstance(style_index, int)
            or not 1 <= style_index <= int(batch["requested_count"])
        ):
            raise ValueError("style_index is outside the batch range")

    @classmethod
    def _require_owned_listing_ready_style(
        cls,
        connection: sqlite3.Connection,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        style_index: int,
    ) -> None:
        cls._require_owned_style(
            connection, batch_id, workspace_id, owner_user_id, style_index
        )
        title = connection.execute(
            """SELECT 1
               FROM pod_customization_style_titles AS titles
               INNER JOIN pod_customization_style_copy AS copies
                 ON copies.batch_id = titles.batch_id
                AND copies.style_index = titles.style_index
               WHERE titles.batch_id = ? AND titles.style_index = ?
                 AND titles.status = 'completed'
                 AND TRIM(copies.title) <> ''
                 AND TRIM(copies.english_title) <> ''
                 AND TRIM(copies.description) <> ''""",
            (batch_id, style_index),
        ).fetchone()
        images = connection.execute(
            """SELECT COUNT(*)
               FROM pod_customization_style_grid_results AS results
               INNER JOIN pod_customization_style_grid_publications AS publications
                 ON publications.result_id = results.result_id
               WHERE results.batch_id = ? AND results.style_index = ?
                 AND results.status = 'completed'
                 AND TRIM(publications.public_url) <> ''""",
            (batch_id, style_index),
        ).fetchone()
        if title is None or int(images[0]) != 4:
            raise PodRepositoryError("POD style is not ready for Dianxiaomi export", 409)

    @staticmethod
    def _upsert_style_copy_record(
        connection: sqlite3.Connection,
        batch_id: str,
        style_index: int,
        *,
        values: dict[str, str],
        now: str,
    ) -> None:
        connection.execute(
            """INSERT INTO pod_customization_style_copy
               (batch_id, style_index, title, english_title, description, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(batch_id, style_index) DO UPDATE SET
                 title = excluded.title,
                 english_title = excluded.english_title,
                 description = excluded.description,
                 updated_at = excluded.updated_at""",
            (
                batch_id,
                style_index,
                values["title"],
                values["english_title"],
                values["description"],
                now,
                now,
            ),
        )

    def get_batch_internal(self, batch_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT workspace_id, owner_user_id FROM pod_customization_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD batch not found", 404)
        return self.get_batch(batch_id, row["workspace_id"], row["owner_user_id"])

    def list_batch_overview(
        self,
        workspace_id: str,
        owner_user_id: str,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """近期批次的基础列投影（进度总览用）：不走 ``get_batch`` 的 8+ 表逐批查询。"""
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT batch_id, title, status, requested_count, processed_count,
                          created_at, updated_at
                   FROM pod_customization_batches
                   WHERE workspace_id = ? AND owner_user_id = ?
                   ORDER BY created_at DESC, batch_id LIMIT ?""",
                (workspace_id, owner_user_id, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_batches(
        self,
        workspace_id: str,
        owner_user_id: str,
        *,
        limit: int,
        offset: int,
        mode: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        mode_clause = " AND mode = ?" if mode else ""
        mode_args = (mode,) if mode else ()
        with self._connect() as connection:
            total = int(connection.execute(
                f"""SELECT COUNT(*) FROM pod_customization_batches
                   WHERE workspace_id = ? AND owner_user_id = ?{mode_clause}""",
                (workspace_id, owner_user_id, *mode_args),
            ).fetchone()[0])
            rows = connection.execute(
                f"""SELECT * FROM pod_customization_batches
                   WHERE workspace_id = ? AND owner_user_id = ?{mode_clause}
                   ORDER BY created_at DESC, batch_id LIMIT ? OFFSET ?""",
                (workspace_id, owner_user_id, *mode_args, limit, offset),
            ).fetchall()
        return [
            self.get_batch(row["batch_id"], workspace_id, owner_user_id)
            for row in rows
        ], total

    def recover_interrupted_batches(self) -> int:
        now = _now()
        message = "上次运行未正常结束（强制关机或断电），批次已停止，未完成款式已记为失败，可整款重试"
        with self._connect() as connection:
            # 断电/强杀后批次可能停在任意非终态：既有正在生成的阶段，也有
            # 只入队未开工的 queued，以及暂停/取消请求尚未落地的过渡态。
            # 三者都必须收敛到终态，否则前端会一直显示「运行中」且无法重试。
            rows = connection.execute(
                """SELECT batch_id FROM pod_customization_batches
                   WHERE status IN ('queued', 'generating_patterns', 'compositing',
                                    'generating_titles', 'pausing', 'cancelling')"""
            ).fetchall()
            for row in rows:
                batch_id = row["batch_id"]
                connection.execute(
                    """UPDATE pod_customization_generation_calls
                       SET status = 'interrupted', error_message = ?, finished_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'running')""",
                    (message, now, batch_id),
                )
                connection.execute(
                    """UPDATE pod_customization_style_titles
                       SET status = 'failed', error_message = ?, updated_at = ?, finished_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                    (message, now, now, batch_id),
                )
                connection.execute(
                    """UPDATE pod_customization_batch_items
                       SET status = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN 'completed'
                             ELSE 'failed'
                           END,
                           error_message = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN error_message
                             ELSE ?
                           END,
                           updated_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'generating_pattern', 'compositing', 'optimizing_scene')""",
                    (message, now, batch_id),
                )
                connection.execute(
                    """UPDATE pod_customization_style_grid_results
                       SET status = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN 'completed'
                             ELSE 'failed'
                           END,
                           error_message = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN error_message
                             ELSE ?
                           END,
                           updated_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'generating_pattern', 'compositing', 'optimizing_scene')""",
                    (message, now, batch_id),
                )
                self._refresh_counts(connection, batch_id, now)
                counts = connection.execute(
                    """SELECT completed_count, failed_count FROM pod_customization_batches WHERE batch_id = ?""",
                    (batch_id,),
                ).fetchone()
                title_count = int(connection.execute(
                    "SELECT COUNT(*) FROM pod_customization_style_titles WHERE batch_id = ?", (batch_id,)
                ).fetchone()[0])
                connection.execute(
                    """UPDATE pod_customization_batches
                       SET status = ?, execution_epoch = execution_epoch + 1,
                           error_message = ?, updated_at = ?, finished_at = ? WHERE batch_id = ?""",
                    ("partial_failure" if int(counts["completed_count"]) > 0 else "failed", message, now, now, batch_id),
                )
            # 关机围栏（pause_billing_runs_for_shutdown）在旧版本里只收敛了批次与在途
            # 调用，漏掉 style_grid_results：那类批次当时已被判成 partial_failure/failed，
            # 上面按「非终态批次」收敛的分支永远不会再选中它，剩下的 queued 款式就会
            # 一直显示「等待生成」且无法整款重试。这里对已终态批次再兜一遍。
            stranded = connection.execute(
                """SELECT DISTINCT batches.batch_id FROM pod_customization_batches AS batches
                   INNER JOIN pod_customization_style_grid_results AS results
                     ON results.batch_id = batches.batch_id
                   WHERE batches.status IN ('partial_failure', 'failed')
                     AND results.status IN ('queued', 'generating_pattern', 'compositing',
                                            'optimizing_scene')"""
            ).fetchall()
            for row in stranded:
                batch_id = row["batch_id"]
                connection.execute(
                    """UPDATE pod_customization_style_grid_results
                       SET status = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN 'completed'
                             ELSE 'failed'
                           END,
                           error_message = CASE
                             WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN error_message
                             ELSE ?
                           END,
                           updated_at = ?
                       WHERE batch_id = ?
                         AND status IN ('queued', 'generating_pattern', 'compositing', 'optimizing_scene')""",
                    (message, now, batch_id),
                )
                self._refresh_counts(connection, batch_id, now)
            # 同样兜底标题行：旧版取消/失败路径（fail_unready_titles 只收敛四图不全
            # 的款）会把「四图已齐、标题仍停在 queued/generating」的款式留在已终态批次
            # 里；这类批次不会再进入上面的「非终态批次」分支，于是标题既不失败也无法
            # 重试（标题重试要求 status='failed' 且 style_task_id 非空）。这里按已终态
            # 批次再兜一遍，并把缺失的 style_task_id 从生成调用回填，使其可重试。
            leaked_titles = connection.execute(
                """SELECT DISTINCT batches.batch_id FROM pod_customization_batches AS batches
                   INNER JOIN pod_customization_style_titles AS titles
                     ON titles.batch_id = batches.batch_id
                   WHERE batches.status IN ('completed', 'partial_failure', 'failed', 'cancelled')
                     AND titles.status IN ('queued', 'generating')"""
            ).fetchall()
            for row in leaked_titles:
                connection.execute(
                    """UPDATE pod_customization_style_titles AS titles
                       SET style_task_id = CASE WHEN style_task_id = '' THEN COALESCE(
                               (SELECT calls.call_id FROM pod_customization_generation_calls AS calls
                                WHERE calls.batch_id = titles.batch_id
                                  AND calls.call_index = titles.style_index
                                ORDER BY calls.created_at DESC, calls.rowid DESC LIMIT 1),
                               style_task_id
                           ) ELSE style_task_id END,
                           status = 'failed', title = '', normalized_title = NULL,
                           visual_tags_json = '{}', error_message = ?, updated_at = ?, finished_at = ?
                       WHERE titles.batch_id = ? AND titles.status IN ('queued', 'generating')""",
                    (message, now, now, row["batch_id"]),
                )
            legacy_rows = connection.execute(
                """SELECT batch_id, completed_count FROM pod_customization_batches
                   WHERE status = 'billing_auth_required'"""
            ).fetchall()
            for row in legacy_rows:
                connection.execute(
                    """UPDATE pod_customization_batches
                       SET status = ?, execution_epoch = execution_epoch + 1,
                           error_message = ?, updated_at = ?, finished_at = ?
                       WHERE batch_id = ? AND status = 'billing_auth_required'""",
                    (
                        "partial_failure" if int(row["completed_count"]) > 0 else "failed",
                        message,
                        now,
                        now,
                        row["batch_id"],
                    ),
                )
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settlement_pending', error_message = ?, updated_at = ?
                   WHERE status = 'auth_required'""",
                (message, now),
            )
        return len(rows) + len(legacy_rows)

    def list_queued_batch_ids(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT batches.batch_id FROM pod_customization_batches AS batches
                   INNER JOIN pod_customization_style_grid_batches AS style_grids
                     ON style_grids.batch_id = batches.batch_id
                   WHERE batches.status = 'queued' ORDER BY batches.created_at"""
            ).fetchall()
        return [row["batch_id"] for row in rows]

    def create_billing_run(
        self,
        *,
        action_key: str,
        action_type: str,
        target_id: str,
        batch_id: str,
        actor_id: str,
        workspace_id: str,
        plan: PodCallPlan,
        grant: PodExecutionGrant,
        action_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_id = uuid.uuid4().hex
        now = _now()
        plan_json = self._billing_plan_json(plan)
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_billing_runs
                   (run_id, action_key, action_type, target_id, batch_id, workspace_id,
                    owner_user_id, freeze_id, rule_version, grant_expires_at, plan_json, action_payload_json,
                    status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'authorized', ?, ?)""",
                (
                    run_id,
                    action_key,
                    action_type,
                    target_id,
                    batch_id,
                    workspace_id,
                    actor_id,
                    grant.freeze_id,
                    grant.rule_version,
                    grant.expires_at,
                    plan_json,
                    json.dumps(action_payload or {}, ensure_ascii=False, separators=(",", ":")),
                    now,
                    now,
                ),
            )
            connection.executemany(
                """INSERT INTO pod_customization_billing_outcomes
                   (run_id, call_id, feature, status, updated_at)
                   VALUES (?, ?, ?, 'planned', ?)""",
                [(run_id, call.call_id, call.feature, now) for call in plan.calls],
            )
        return self.get_billing_run(run_id, workspace_id, actor_id)

    @staticmethod
    def _billing_plan_json(plan: PodCallPlan) -> str:
        return json.dumps(
            {
                "idempotency_key": plan.idempotency_key,
                "calls": [call.payload() for call in plan.calls],
                "semi_item_count": plan.semi_item_count,
                # 列式生成按组上报：缺了这个字段，重启后重建的计划会退回「按款」展开，
                # 冻结 link_count 与结算 item 数不一致 → 远端 400，冻结积分无法释放。
                "column_style_count": plan.column_style_count,
                "free_variants": list(plan.free_variants),
                "image_grant_provider": plan.image_grant_provider,
                "billing_profile": plan.billing_profile,
                # v2 账本字段：重启后重建计划必须还原同样的 module / 单元 ID，
                # 否则续跑与结算会重新推导出不一致的结算单元。
                "module": plan.module,
                "unit_kind": plan.unit_kind,
                "unit_ids": list(plan.unit_ids),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def create_billing_intent(
        self,
        *,
        action_key: str,
        action_type: str,
        target_id: str,
        batch_id: str,
        actor_id: str,
        workspace_id: str,
        plan: PodCallPlan,
        action_payload: dict[str, Any] | None = None,
        module: str = "",
        unit_kind: str = "",
        link_count: int = 0,
        item_count: int = 0,
        device_id: str = "",
    ) -> dict[str, Any]:
        """先落意图账：只有计划与状态，没有 ``freeze_id``。

        冻结成功后用 ``attach_billing_freeze`` 把快照一次性回填；进程若在
        「冻结成功 → 回填」之间崩溃，这一行仍为 ``intent``，启动对账可用同一
        ``action_key`` 重放冻结接管。
        """
        run_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_billing_runs
                   (run_id, action_key, action_type, target_id, batch_id, workspace_id,
                    owner_user_id, freeze_id, rule_version, grant_expires_at, plan_json,
                    action_payload_json, status, module, unit_kind, billing_profile,
                    link_count, item_count, device_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, '', ?, ?, 'intent', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    action_key,
                    action_type,
                    target_id,
                    batch_id,
                    workspace_id,
                    actor_id,
                    self._billing_plan_json(plan),
                    json.dumps(action_payload or {}, ensure_ascii=False, separators=(",", ":")),
                    module,
                    unit_kind,
                    plan.billing_profile,
                    link_count,
                    item_count,
                    device_id,
                    now,
                    now,
                ),
            )
            connection.executemany(
                """INSERT INTO pod_customization_billing_outcomes
                   (run_id, call_id, feature, status, updated_at)
                   VALUES (?, ?, ?, 'planned', ?)""",
                [(run_id, call.call_id, call.feature, now) for call in plan.calls],
            )
        return self.get_billing_run(run_id, workspace_id, actor_id)

    def attach_billing_freeze(
        self,
        action_key: str,
        *,
        freeze_id: str,
        rule_version: int = 0,
        grant_expires_at: str = "",
        frozen_points: float | None = None,
        link_prices: Sequence[float] = (),
        unit_ids: Sequence[str] = (),
        multiplier_percent: int = 100,
        settle_deadline: str = "",
        freeze_raw: Mapping[str, Any] | None = None,
        module: str = "",
        unit_kind: str = "",
        billing_profile: str = "",
        link_count: int = 0,
        item_count: int = 0,
        device_id: str = "",
    ) -> bool:
        """CAS：``intent`` → ``authorized``，一次性写入全部冻结快照。

        返回 False 表示该行已不是 intent（重复回填 / 已被对账接管），调用方不应
        再当作首次成功处理。金额原样存 API 回执值，不换算、不取整。
        """
        now = _now()
        # None = 回执里没有金额快照（v1 兼容期）：不能据此把动作判成零计费。
        zero_billed = (
            0
            if frozen_points is None
            else (1 if float(frozen_points or 0) == 0 else 0)
        )
        stored_points = 0.0 if frozen_points is None else float(frozen_points)
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'authorized', freeze_id = ?, rule_version = ?,
                       grant_expires_at = ?, frozen_points = ?, link_prices_json = ?,
                       unit_ids_json = ?, multiplier_percent = ?, settle_deadline = ?,
                       freeze_raw_json = ?, zero_billed = ?,
                       module = CASE WHEN ? <> '' THEN ? ELSE module END,
                       unit_kind = CASE WHEN ? <> '' THEN ? ELSE unit_kind END,
                       billing_profile = CASE WHEN ? <> '' THEN ? ELSE billing_profile END,
                       link_count = CASE WHEN ? > 0 THEN ? ELSE link_count END,
                       item_count = CASE WHEN ? > 0 THEN ? ELSE item_count END,
                       device_id = CASE WHEN ? <> '' THEN ? ELSE device_id END,
                       error_message = '', updated_at = ?
                   WHERE action_key = ? AND status = 'intent'""",
                (
                    str(freeze_id),
                    int(rule_version or 0),
                    str(grant_expires_at or ""),
                    stored_points,
                    json.dumps([float(value) for value in link_prices], separators=(",", ":")),
                    json.dumps([str(value) for value in unit_ids], ensure_ascii=False, separators=(",", ":")),
                    int(multiplier_percent or 100),
                    str(settle_deadline or ""),
                    json.dumps(dict(freeze_raw or {}), ensure_ascii=False, separators=(",", ":")),
                    zero_billed,
                    module,
                    module,
                    unit_kind,
                    unit_kind,
                    billing_profile,
                    billing_profile,
                    int(link_count or 0),
                    int(link_count or 0),
                    int(item_count or 0),
                    int(item_count or 0),
                    device_id,
                    device_id,
                    now,
                    action_key,
                ),
            )
        return result.rowcount == 1

    def get_billing_run(
        self, run_id: str, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_billing_runs
                   WHERE run_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (run_id, workspace_id, owner_user_id),
            ).fetchone()
            outcomes = (
                connection.execute(
                    """SELECT call_id, feature, status, updated_at
                       FROM pod_customization_billing_outcomes
                       WHERE run_id = ? ORDER BY rowid""",
                    (run_id,),
                ).fetchall()
                if row is not None
                else []
            )
        if row is None:
            raise PodRepositoryError("POD billing run not found", 404)
        result = dict(row)
        result["plan"] = json.loads(result.pop("plan_json"))
        result["action_payload"] = json.loads(result.pop("action_payload_json"))
        result["outcomes"] = [dict(outcome) for outcome in outcomes]
        return result

    def find_billing_run_by_action_key(self, action_key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT run_id, workspace_id, owner_user_id
                   FROM pod_customization_billing_runs WHERE action_key = ?""",
                (str(action_key),),
            ).fetchone()
        if row is None:
            return None
        return self.get_billing_run(row["run_id"], row["workspace_id"], row["owner_user_id"])

    def mark_billing_intent_failed(self, action_key: str, error_message: str) -> None:
        """保留意图行，只记错误：用户重发或启动对账会用同一 key 重放。"""
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET error_message = ?, updated_at = ?
                   WHERE action_key = ? AND status = 'intent'""",
                (_safe_error(error_message), _now(), action_key),
            )

    def list_non_terminal_billing_runs(
        self,
        workspace_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """启动 / 定时对账只捞非终态行。"""
        active = self.BILLING_ACTIVE_STATUSES
        placeholders = ",".join("?" for _ in active)
        clauses = [f"status IN ({placeholders})"]
        params: list[Any] = list(active)
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT run_id, workspace_id, owner_user_id
                    FROM pod_customization_billing_runs
                    WHERE {' AND '.join(clauses)}
                    ORDER BY created_at, run_id""",
                tuple(params),
            ).fetchall()
        return [
            self.get_billing_run(row["run_id"], row["workspace_id"], row["owner_user_id"])
            for row in rows
        ]

    def list_billing_run_owners(self) -> list[tuple[str, str]]:
        active = self.BILLING_ACTIVE_STATUSES
        placeholders = ",".join("?" for _ in active)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT DISTINCT workspace_id, owner_user_id
                    FROM pod_customization_billing_runs
                    WHERE status IN ({placeholders})""",
                active,
            ).fetchall()
        return [(str(row["workspace_id"]), str(row["owner_user_id"])) for row in rows]

    def find_billing_run_by_freeze_id(self, freeze_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT run_id, workspace_id, owner_user_id
                   FROM pod_customization_billing_runs WHERE freeze_id = ?""",
                (str(freeze_id),),
            ).fetchone()
        if row is None:
            return None
        return self.get_billing_run(row["run_id"], row["workspace_id"], row["owner_user_id"])

    def finish_billing_from_probe(
        self, action_key: str, to_status: str, reason: str = ""
    ) -> bool:
        """对账探活后的关单（不经过结算接口，金额已在回执里）。"""
        if to_status not in {"settled", "expired_released", "orphaned"}:
            raise ValueError(f"unsupported probe terminal status: {to_status}")
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = ?, error_message = ?, updated_at = ?,
                       settled_at = CASE WHEN ? = 'settled' THEN ? ELSE settled_at END
                   WHERE action_key = ?
                     AND status NOT IN ('settled', 'abandoned', 'expired_released',
                                        'orphaned', 'anomaly')""",
                (to_status, _safe_error(reason), now, to_status, now, action_key),
            )
        return result.rowcount == 1

    def insert_recon_run(
        self,
        *,
        scope: str,
        workspace_id: str,
        owner_user_id: str,
        checked_count: int,
        repaired_count: int = 0,
        loss_count: int = 0,
        loss_points: float = 0.0,
        daily_difference: float = 0.0,
        note: str = "",
        started_at: str = "",
    ) -> dict[str, Any]:
        run_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_billing_recon_runs
                   (run_id, workspace_id, owner_user_id, scope, checked_count,
                    repaired_count, loss_count, loss_points, daily_difference, note,
                    started_at, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    workspace_id,
                    owner_user_id,
                    scope,
                    int(checked_count),
                    int(repaired_count),
                    int(loss_count),
                    float(loss_points),
                    float(daily_difference),
                    str(note or ""),
                    str(started_at or now),
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM pod_customization_billing_recon_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return dict(row) if row is not None else {}

    def list_recon_runs(
        self, workspace_id: str, owner_user_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_billing_recon_runs
                   WHERE workspace_id = ? AND owner_user_id = ?
                   ORDER BY started_at DESC LIMIT ?""",
                (workspace_id, owner_user_id, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_daily_billing_rows(
        self, workspace_id: str, owner_user_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """日报用的原始行：该用户全部账本行与结算行（按时间在调用方过滤）。"""
        with self._connect() as connection:
            runs = connection.execute(
                """SELECT * FROM pod_customization_billing_runs
                   WHERE workspace_id = ? AND owner_user_id = ?""",
                (workspace_id, owner_user_id),
            ).fetchall()
            settlements = connection.execute(
                """SELECT settlements.* FROM pod_customization_billing_settlements AS settlements
                   INNER JOIN pod_customization_billing_runs AS runs
                     ON runs.freeze_id = settlements.freeze_id
                   WHERE runs.workspace_id = ? AND runs.owner_user_id = ?""",
                (workspace_id, owner_user_id),
            ).fetchall()
        return [dict(row) for row in runs], [dict(row) for row in settlements]

    def list_pending_billing_runs(
        self, workspace_id: str, owner_user_id: str
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id FROM pod_customization_billing_runs
                   WHERE workspace_id = ? AND owner_user_id = ?
                     AND status IN ('intent', 'authorized', 'resume_claimed', 'settling',
                                    'settlement_pending', 'auth_required')
                   ORDER BY created_at, run_id""",
                (workspace_id, owner_user_id),
            ).fetchall()
        return [self.get_billing_run(row["run_id"], workspace_id, owner_user_id) for row in rows]

    def list_settlement_pending_runs(self) -> list[tuple[str, str, str]]:
        """List all settlement_pending billing runs for automatic release sweeps."""
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id, workspace_id, owner_user_id
                   FROM pod_customization_billing_runs
                   WHERE status = 'settlement_pending'
                   ORDER BY created_at, run_id"""
            ).fetchall()
        return [(str(row["run_id"]), str(row["workspace_id"]), str(row["owner_user_id"])) for row in rows]

    def start_billing_call(self, action_key: str, call_id: str, feature: str) -> None:
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT outcomes.status, outcomes.feature
                   FROM pod_customization_billing_outcomes AS outcomes
                   INNER JOIN pod_customization_billing_runs AS runs ON runs.run_id = outcomes.run_id
                   WHERE runs.action_key = ? AND outcomes.call_id = ?""",
                (action_key, call_id),
            ).fetchone()
            if row is None or row["feature"] != feature:
                raise PodRepositoryError("POD billing call is not in the frozen plan", 409)
            if row["status"] != "planned":
                raise PodRepositoryError("POD billing call was already started", 409)
            connection.execute(
                """UPDATE pod_customization_billing_outcomes
                   SET status = 'started', updated_at = ?
                   WHERE run_id = (SELECT run_id FROM pod_customization_billing_runs WHERE action_key = ?)
                     AND call_id = ?""",
                (now, action_key, call_id),
            )
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET updated_at = ?, error_message = '' WHERE action_key = ?""",
                (now, action_key),
            )

    def record_billing_outcome(
        self, action_key: str, outcome: PodCallOutcome
    ) -> None:
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT outcomes.status, outcomes.feature
                   FROM pod_customization_billing_outcomes AS outcomes
                   INNER JOIN pod_customization_billing_runs AS runs ON runs.run_id = outcomes.run_id
                   WHERE runs.action_key = ? AND outcomes.call_id = ?""",
                (action_key, outcome.call_id),
            ).fetchone()
            if row is None or row["feature"] != outcome.feature:
                raise PodRepositoryError("POD billing call is not in the frozen plan", 409)
            if row["status"] in {"success", "no_return"}:
                if row["status"] != outcome.status:
                    raise PodRepositoryError("POD billing call has conflicting outcomes", 409)
                return
            connection.execute(
                """UPDATE pod_customization_billing_outcomes
                   SET status = ?, updated_at = ?
                   WHERE run_id = (SELECT run_id FROM pod_customization_billing_runs WHERE action_key = ?)
                     AND call_id = ?""",
                (outcome.status, now, action_key, outcome.call_id),
            )
            connection.execute(
                "UPDATE pod_customization_billing_runs SET updated_at = ? WHERE action_key = ?",
                (now, action_key),
            )

    def prepare_billing_settlement(self, action_key: str) -> tuple[PodCallOutcome, ...]:
        """Freeze known outcomes for settlement without guessing crash-window calls."""
        now = _now()
        with self._connect() as connection:
            uncertain = connection.execute(
                """SELECT outcomes.call_id
                   FROM pod_customization_billing_outcomes AS outcomes
                   INNER JOIN pod_customization_billing_runs AS runs ON runs.run_id = outcomes.run_id
                   WHERE runs.action_key = ? AND outcomes.status = 'started' LIMIT 1""",
                (action_key,),
            ).fetchone()
        if uncertain is not None:
            message = (
                "POD provider call outcome is uncertain after interruption; "
                "automatic settlement is blocked"
            )
            self.mark_billing_pending(action_key, message)
            raise PodRepositoryError(message, 409)
        with self._connect() as connection:
            run = connection.execute(
                """SELECT run_id, batch_id, freeze_id, status
                   FROM pod_customization_billing_runs WHERE action_key = ?""",
                (action_key,),
            ).fetchone()
            if run is None:
                raise PodRepositoryError("POD billing run not found", 404)
            if not run["freeze_id"]:
                raise PodRepositoryError(
                    "POD billing intent has no freeze; replay it before settling", 409
                )
            if run["status"] in self.BILLING_TERMINAL_STATUSES:
                raise PodRepositoryError("POD billing run is already closed", 409)
            if run["batch_id"]:
                batch = connection.execute(
                    "SELECT status FROM pod_customization_batches WHERE batch_id = ?",
                    (run["batch_id"],),
                ).fetchone()
                if batch is not None and batch["status"] != "settlement_pending":
                    connection.execute(
                        """UPDATE pod_customization_billing_runs
                           SET result_status = ? WHERE action_key = ? AND result_status = ''""",
                        (batch["status"], action_key),
                    )
            connection.execute(
                """UPDATE pod_customization_billing_outcomes
                   SET status = 'no_return', updated_at = ?
                   WHERE run_id = ? AND status = 'planned'""",
                (now, run["run_id"]),
            )
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settling', error_message = '', updated_at = ?
                   WHERE run_id = ?
                     AND status IN ('authorized', 'resume_claimed', 'settling',
                                    'settlement_pending', 'auth_required')""",
                (now, run["run_id"]),
            )
            rows = connection.execute(
                """SELECT call_id, feature, status FROM pod_customization_billing_outcomes
                   WHERE run_id = ? ORDER BY rowid""",
                (run["run_id"],),
            ).fetchall()
        return tuple(PodCallOutcome(row["call_id"], row["feature"], row["status"]) for row in rows)

    def release_started_outcomes(self, action_key: str) -> int:
        """探活确认冻结仍有效后，把「已发起但结果未知」的调用判为 no_return。"""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_outcomes
                   SET status = 'no_return', updated_at = ?
                   WHERE run_id = (SELECT run_id FROM pod_customization_billing_runs WHERE action_key = ?)
                     AND status = 'started'""",
                (now, action_key),
            )
        return result.rowcount

    def prepare_billing_close(self, action_key: str) -> tuple[PodCallOutcome, ...]:
        """用户主动放弃：已成功的调用照常计费，未完成（planned / started）按失败收口。"""
        now = _now()
        with self._connect() as connection:
            run = connection.execute(
                """SELECT run_id, freeze_id, status FROM pod_customization_billing_runs
                   WHERE action_key = ?""",
                (action_key,),
            ).fetchone()
            if run is None:
                raise PodRepositoryError("POD billing run not found", 404)
            if not run["freeze_id"]:
                raise PodRepositoryError(
                    "POD billing intent has no freeze; replay it before closing", 409
                )
            if run["status"] in self.BILLING_TERMINAL_STATUSES:
                raise PodRepositoryError("POD billing run is already closed", 409)
            connection.execute(
                """UPDATE pod_customization_billing_outcomes
                   SET status = 'no_return', updated_at = ?
                   WHERE run_id = ? AND status IN ('planned', 'started')""",
                (now, run["run_id"]),
            )
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settling', error_message = '', updated_at = ?
                   WHERE run_id = ?
                     AND status IN ('authorized', 'resume_claimed', 'settling',
                                    'settlement_pending', 'auth_required')""",
                (now, run["run_id"]),
            )
            rows = connection.execute(
                """SELECT call_id, feature, status FROM pod_customization_billing_outcomes
                   WHERE run_id = ? ORDER BY rowid""",
                (run["run_id"],),
            ).fetchall()
        return tuple(PodCallOutcome(row["call_id"], row["feature"], row["status"]) for row in rows)

    def mark_billing_pending(self, action_key: str, error_message: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settlement_pending', error_message = ?, updated_at = ?
                   WHERE action_key = ?
                     AND status IN ('authorized', 'resume_claimed', 'settling',
                                    'settlement_pending', 'auth_required')""",
                (_safe_error(error_message), _now(), action_key),
            )

    def mark_billing_auth_required(self, action_key: str, error_message: str) -> None:
        """Backward-compatible alias for callers from the pre-fencing API.

        ``auth_required`` is no longer used as a recovery gate.  Persisting the
        action as ``settlement_pending`` keeps the old method harmless while
        allowing the normal settlement/resume path to proceed.
        """
        self.mark_billing_pending(action_key, error_message)

    def mark_billing_authorized(
        self, action_key: str, *, rule_version: int, expires_at: str
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'authorized', rule_version = ?, grant_expires_at = ?,
                       error_message = '', updated_at = ?
                   WHERE action_key = ?
                     AND status IN ('authorized', 'resume_claimed', 'settlement_pending',
                                    'auth_required')""",
                (rule_version, expires_at, _now(), action_key),
            )

    def claim_billing_resume(
        self, run_id: str, workspace_id: str, owner_user_id: str
    ) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'resume_claimed', error_message = '', updated_at = ?
                   WHERE run_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status IN ('settlement_pending')""",
                (_now(), run_id, workspace_id, owner_user_id),
            )
        return result.rowcount == 1

    def mark_billing_settled(
        self, action_key: str, *, release_reason: str = "normal"
    ) -> bool:
        """CAS：``settling`` / ``settlement_pending`` → ``settled``。

        结算入口至少三条（用户重试、启动扫描、关机前收尾），无条件 UPDATE 会让
        后写覆盖先写。返回 False 表示该行已不在可结算状态（重复结算 / 已被收口）。
        """
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settled', release_reason = ?, error_message = '',
                       updated_at = ?, settled_at = ?
                   WHERE action_key = ?
                     AND status IN ('settling', 'settlement_pending')""",
                (str(release_reason or ""), now, now, action_key),
            )
        return result.rowcount == 1

    def terminate_billing_run(
        self, action_key: str, to_status: str, reason: str = ""
    ) -> bool:
        """把非终态行推进到确定终态；只接受四个终态目标。"""
        if to_status not in {"orphaned", "expired_released", "anomaly", "abandoned"}:
            raise ValueError(f"unsupported billing terminal status: {to_status}")
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                f"""UPDATE pod_customization_billing_runs
                    SET status = ?, error_message = ?, updated_at = ?
                    WHERE action_key = ?
                      AND status NOT IN ({','.join('?' for _ in self.BILLING_TERMINAL_STATUSES)})""",
                (
                    to_status,
                    _safe_error(reason),
                    now,
                    action_key,
                    *self.BILLING_TERMINAL_STATUSES,
                ),
            )
        return result.rowcount == 1

    def insert_settlement(
        self,
        *,
        freeze_id: str,
        source: str,
        expected_points: float = 0.0,
        charged_points: float = 0.0,
        refunded_points: float = 0.0,
        released_points: float | None = None,
        retained_points: float | None = None,
        release_reason: str = "",
        rule_version: str = "",
        raw_response: Mapping[str, Any] | None = None,
        settlement_id: str = "",
        items: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """一次结算 / 收口一行，明细同事务写入。

        ``freeze_id`` 唯一：重复结算（重试、启动扫描）命中唯一冲突时返回既有行，
        不产生第二条账。金额全部来自服务端回执，客户端不做加减。
        """
        if source not in {"settle", "close", "ttl"}:
            raise ValueError(f"unsupported settlement source: {source}")
        settlement_key = str(settlement_id or uuid.uuid4().hex)
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM pod_customization_billing_settlements WHERE freeze_id = ?",
                (str(freeze_id),),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            connection.execute(
                """INSERT INTO pod_customization_billing_settlements
                   (settlement_id, freeze_id, source, expected_points, charged_points,
                    refunded_points, released_points, retained_points, release_reason,
                    rule_version, raw_response_json, created_at, settled_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    settlement_key,
                    str(freeze_id),
                    source,
                    float(expected_points or 0),
                    float(charged_points or 0),
                    float(refunded_points or 0),
                    None if released_points is None else float(released_points),
                    None if retained_points is None else float(retained_points),
                    str(release_reason or ""),
                    str(rule_version or ""),
                    json.dumps(dict(raw_response or {}), ensure_ascii=False, separators=(",", ":")),
                    now,
                    now,
                ),
            )
            connection.executemany(
                """INSERT INTO pod_customization_billing_settlement_items
                   (settlement_id, link_idx, unit_id, feature_status_json,
                    charged_points, refunded_points)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (
                        settlement_key,
                        int(item.get("link_idx") or 0),
                        str(item.get("unit_id") or ""),
                        json.dumps(
                            item.get("feature_status") or {},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        float(item.get("charged_points") or 0),
                        float(item.get("refunded_points") or 0),
                    )
                    for item in items
                ],
            )
            row = connection.execute(
                "SELECT * FROM pod_customization_billing_settlements WHERE settlement_id = ?",
                (settlement_key,),
            ).fetchone()
        return dict(row) if row is not None else {}

    def expire_stale_intents(self, *, older_than_hours: int = 24) -> int:
        """超过窗口仍没拿到 ``freeze_id``、且从未冻结成功的意图行转 ``abandoned``。"""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=max(1, int(older_than_hours)))
        ).isoformat()
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'abandoned', error_message = ?, updated_at = ?
                   WHERE status = 'intent' AND freeze_id IS NULL AND created_at < ?""",
                ("意图超过 24 小时未取得冻结单号，自动作废", now, cutoff),
            )
        return result.rowcount


    def recover_billing_runs(self) -> int:
        now = _now()
        message = "本机服务中断，已完成结果保留，未完成调用按失败结算"
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id FROM pod_customization_billing_runs
                   WHERE status IN ('authorized', 'resume_claimed', 'settling')"""
            ).fetchall()
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settlement_pending', error_message = ?, updated_at = ?
                   WHERE status IN ('authorized', 'resume_claimed', 'settling')""",
                (message, now),
            )
        return len(rows)

    def pause_billing_runs_for_shutdown(self) -> int:
        """Fence every active POD execution before its thread pools are closed.

        ThreadPoolExecutor cannot interrupt a provider call that is already
        running.  Incrementing ``execution_epoch`` first makes any late result
        from that call a no-op (the repository raises ``PodExecutionExpired``),
        so an old worker can never mutate a subsequent service instance.
        """
        now = _now()
        message = "本机服务中断，已完成结果保留，未完成调用按失败结算"
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id, batch_id FROM pod_customization_billing_runs
                   WHERE status = 'authorized'"""
            ).fetchall()
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET status = 'settlement_pending', error_message = ?, updated_at = ?
                   WHERE status = 'authorized'""",
                (message, now),
            )
            active_batches = connection.execute(
                """SELECT batch_id FROM pod_customization_batches
                   WHERE status IN ('queued', 'generating_patterns', 'compositing', 'generating_titles')"""
            ).fetchall()
            active_ids = [str(row["batch_id"]) for row in active_batches]
            if active_ids:
                placeholders = ",".join("?" for _ in active_ids)
                connection.execute(
                    f"""UPDATE pod_customization_generation_calls
                        SET status = 'interrupted', error_message = ?, finished_at = ?
                        WHERE batch_id IN ({placeholders}) AND status IN ('queued', 'running')""",
                    (message, now, *active_ids),
                )
                connection.execute(
                    f"""UPDATE pod_customization_batch_items
                        SET status = 'failed', error_message = ?, updated_at = ?
                        WHERE batch_id IN ({placeholders})
                          AND status IN ('queued', 'compositing', 'generating_pattern')""",
                    (message, now, *active_ids),
                )
                # 风格网格（v2）批次的结果行存在 style_grid_results，而不是上面那张
                # 旧表。漏掉它会让未完成款式永远停在 queued，前端一直显示
                # 「等待生成」（既不是失败也不能整款重试）。
                connection.execute(
                    f"""UPDATE pod_customization_style_grid_results
                        SET status = CASE
                              WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN 'completed'
                              ELSE 'failed'
                            END,
                            error_message = CASE
                              WHEN pattern_asset_id <> '' AND composite_asset_id <> '' THEN error_message
                              ELSE ?
                            END,
                            updated_at = ?
                        WHERE batch_id IN ({placeholders})
                          AND status IN ('queued', 'generating_pattern', 'compositing', 'optimizing_scene')""",
                    (message, now, *active_ids),
                )
                connection.execute(
                    f"""UPDATE pod_customization_style_titles
                        SET status = 'failed', error_message = ?, updated_at = ?, finished_at = ?
                        WHERE batch_id IN ({placeholders}) AND status IN ('queued', 'generating')""",
                    (message, now, now, *active_ids),
                )
            # Fence all active batches, including batches whose billing row was
            # already moved to a non-authorized state.  This is deliberately a
            # single SQL transition per batch so shutdown is atomic with respect
            # to late worker writes.
            connection.execute(
                """UPDATE pod_customization_batches
                   SET status = CASE WHEN completed_count > 0 THEN 'partial_failure' ELSE 'failed' END,
                       execution_epoch = execution_epoch + 1,
                       error_message = ?, updated_at = ?, last_progress_at = ?, finished_at = ?
                   WHERE status IN ('queued', 'generating_patterns', 'compositing', 'generating_titles')""",
                (message, now, now, now),
            )
        return len(rows)

    def claim_batch(self, batch_id: str, *, allow_billing_resume: bool = False) -> bool:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'generating_patterns', started_at = CASE WHEN started_at = '' THEN ? ELSE started_at END,
                       updated_at = ?, error_message = ''
                   WHERE batch_id = ? AND status = 'queued'""",
                (now, now, batch_id),
            )
        return result.rowcount == 1

    def claim_batch_with_epoch(
        self, batch_id: str, *, allow_billing_resume: bool = False
    ) -> int | None:
        """Atomically claim a batch and return the new epoch, or None if not claimable.

        The epoch is incremented on every successful claim so stale worker threads
        can detect they are operating on a superseded execution context.
        last_progress_at is initialised to the claim timestamp so the reaper has a
        meaningful starting point for inactivity measurement.
        """
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'generating_patterns',
                       execution_epoch = execution_epoch + 1,
                       started_at = CASE WHEN started_at = '' THEN ? ELSE started_at END,
                       updated_at = ?,
                       last_progress_at = ?,
                       error_message = ''
                   WHERE batch_id = ?
                     AND status = 'queued'""",
                (now, now, now, batch_id),
            )
            if result.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        return int(row["execution_epoch"]) if row else None

    def touch_batch_progress(self, batch_id: str, *, execution_epoch: int | None = None) -> None:
        """Refresh the inactivity heartbeat without reviving a stale worker."""
        now = _now()
        with self._connect() as connection:
            if execution_epoch is None:
                result = connection.execute(
                    """UPDATE pod_customization_batches
                       SET last_progress_at = ?, updated_at = ?
                       WHERE batch_id = ?""",
                    (now, now, batch_id),
                )
            else:
                result = connection.execute(
                    """UPDATE pod_customization_batches
                       SET last_progress_at = ?, updated_at = ?
                       WHERE batch_id = ? AND execution_epoch = ?""",
                    (now, now, batch_id, execution_epoch),
                )
            if result.rowcount != 1:
                if execution_epoch is not None:
                    raise PodExecutionExpired(
                        f"progress heartbeat for batch {batch_id} rejected: batch epoch has advanced"
                    )
                raise PodRepositoryError("POD batch not found", 404)

    def reap_stuck_batches(
        self, *, stale_after_seconds: int, limit: int = 100
    ) -> list[dict[str, object]]:
        """Atomically revoke the epoch of batches that have made no progress recently.

        Only batches in active generation states are considered.  The epoch is
        incremented so any in-flight worker thread whose write includes the old
        epoch predicate will produce zero affected rows and should raise
        PodExecutionExpired rather than silently succeeding.

        Returns the list of reaped batches (batch_id, old_epoch, new_status).
        """
        from datetime import datetime, timedelta, timezone

        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
        ).isoformat(timespec="milliseconds")
        now = _now()
        finished_at = now
        timeout_msg = f"batch timed out after {stale_after_seconds}s of inactivity"

        with self._connect() as connection:
            candidates = connection.execute(
                """SELECT batch_id, execution_epoch, completed_count
                   FROM pod_customization_batches
                   WHERE status IN ('generating_patterns', 'compositing', 'generating_titles')
                     AND last_progress_at != ''
                     AND last_progress_at <= ?
                   ORDER BY last_progress_at
                   LIMIT ?""",
                (cutoff, limit),
            ).fetchall()

            reaped: list[dict[str, object]] = []
            for row in candidates:
                batch_id = str(row["batch_id"])
                old_epoch = int(row["execution_epoch"])
                new_status = "partial_failure" if int(row["completed_count"]) > 0 else "failed"

                updated = connection.execute(
                    """UPDATE pod_customization_batches
                       SET status = ?,
                           execution_epoch = execution_epoch + 1,
                           error_message = ?,
                           updated_at = ?,
                           last_progress_at = ?,
                           finished_at = ?
                       WHERE batch_id = ?
                         AND execution_epoch = ?
                         AND status IN ('generating_patterns', 'compositing', 'generating_titles')""",
                    (
                        new_status,
                        timeout_msg,
                        now,
                        now,
                        finished_at,
                        batch_id,
                        old_epoch,
                    ),
                )
                if updated.rowcount != 1:
                    continue

                try:
                    business_logger("pod_processing").warning(
                        "批次超时收割 | batch_id=%s | 新状态=%s | %s",
                        batch_id, new_status, timeout_msg,
                    )
                except Exception:  # noqa: BLE001
                    pass

                # Mark queued/running generation calls and titles terminal so the
                # stale coordinator threads cannot resurrect them.
                connection.execute(
                    """UPDATE pod_customization_generation_calls
                       SET status = 'interrupted', error_message = ?, finished_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'running')""",
                    (timeout_msg, now, batch_id),
                )
                connection.execute(
                    """UPDATE pod_customization_style_titles
                       SET status = 'failed', error_message = ?, updated_at = ?, finished_at = ?
                       WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                    (timeout_msg, now, now, batch_id),
                )
                # Mark queued/running items terminal. Style-grid batches store
                # their items in style_grid_results; legacy batches in batch_items.
                # Updating the wrong table strands the rows non-terminal (stuck
                # style, unretryable). Branch on the batch flavour like
                # fail_remaining_items / recover_interrupted_batches do.
                if self._is_style_grid_batch(connection, batch_id):
                    connection.execute(
                        """UPDATE pod_customization_style_grid_results
                           SET status = 'failed', error_message = ?, updated_at = ?
                           WHERE batch_id = ? AND status IN ('queued', 'generating_pattern', 'compositing')""",
                        (timeout_msg, now, batch_id),
                    )
                else:
                    connection.execute(
                        """UPDATE pod_customization_batch_items
                           SET status = 'failed', error_message = ?, updated_at = ?
                           WHERE batch_id = ? AND status IN ('queued', 'generating_pattern', 'compositing', 'optimizing_scene')""",
                        (timeout_msg, now, batch_id),
                    )
                # Mark any associated billing run settlement_pending when it has
                # an uncertain 'started' outcome; never introduce a nonexistent status.
                connection.execute(
                    """UPDATE pod_customization_billing_runs
                       SET status = 'settlement_pending', error_message = ?, updated_at = ?
                       WHERE batch_id = ?
                         AND status IN ('authorized', 'resume_claimed', 'settling')
                         AND EXISTS (
                             SELECT 1 FROM pod_customization_billing_outcomes o
                             WHERE o.run_id = pod_customization_billing_runs.run_id
                               AND o.status = 'started'
                         )""",
                    (timeout_msg, now, batch_id),
                )

                reaped.append(
                    {"batch_id": batch_id, "old_epoch": old_epoch, "new_status": new_status}
                )
        return reaped

    def set_batch_status(
        self,
        batch_id: str,
        status: str,
        error_message: str = "",
        *,
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        finished_at = now if status in {"completed", "partial_failure", "failed", "cancelled"} else ""
        with self._connect() as connection:
            if execution_epoch is not None:
                result = connection.execute(
                    """UPDATE pod_customization_batches SET status = ?, error_message = ?, updated_at = ?,
                           finished_at = CASE WHEN ? <> '' THEN ? ELSE finished_at END
                       WHERE batch_id = ? AND execution_epoch = ?""",
                    (status, _safe_error(error_message), now, finished_at, finished_at, batch_id, execution_epoch),
                )
            else:
                result = connection.execute(
                    """UPDATE pod_customization_batches SET status = ?, error_message = ?, updated_at = ?,
                           finished_at = CASE WHEN ? <> '' THEN ? ELSE finished_at END
                       WHERE batch_id = ?""",
                    (status, _safe_error(error_message), now, finished_at, finished_at, batch_id),
                )
            if result.rowcount == 1:
                self._try_record_style_event(
                    connection, batch_id, "batch_status", status=status, error=error_message
                )
        if result.rowcount != 1:
            if execution_epoch is not None:
                raise PodExecutionExpired(
                    f"set_batch_status to {status!r} rejected for batch {batch_id}: epoch has advanced"
                )
            raise PodRepositoryError("POD batch not found", 404)

    def get_batch_status(self, batch_id: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM pod_customization_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD batch not found", 404)
        return str(row["status"])

    @staticmethod
    def _raise_if_execution_expired(
        connection: sqlite3.Connection, batch_id: str, execution_epoch: int
    ) -> None:
        row = connection.execute(
            "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        if row is not None and int(row["execution_epoch"]) != execution_epoch:
            raise PodExecutionExpired(
                f"POD batch {batch_id} write rejected: batch epoch has advanced"
            )

    def get_batch_execution_epoch(self, action_key: str) -> int | None:
        """Return the current execution_epoch for the batch associated with this billing action key.

        Returns None if the action key does not map to a known batch.
        Used by PodBillingRun to fence billing writes against a reaped epoch.
        """
        with self._connect() as connection:
            row = connection.execute(
                """SELECT b.execution_epoch
                   FROM pod_customization_batches AS b
                   INNER JOIN pod_customization_billing_runs AS r
                       ON r.batch_id = b.batch_id
                   WHERE r.action_key = ?""",
                (action_key,),
            ).fetchone()
        return int(row["execution_epoch"]) if row is not None else None

    def request_pause(self, batch_id: str) -> bool:
        """Atomically ask the running worker to pause at its next checkpoint."""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches SET status = 'pausing', updated_at = ?
                   WHERE batch_id = ?
                     AND status IN ('queued', 'generating_patterns', 'compositing', 'generating_titles')""",
                (now, batch_id),
            )
            if result.rowcount == 1:
                self._try_record_style_event(
                    connection, batch_id, "pause_requested", status="pausing"
                )
        return result.rowcount == 1

    def request_cancel(self, batch_id: str) -> bool:
        """Atomically ask the running worker to cancel at its next checkpoint."""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches SET status = 'cancelling', updated_at = ?
                   WHERE batch_id = ?
                     AND status IN ('queued', 'generating_patterns', 'compositing', 'generating_titles',
                                    'pausing', 'paused')""",
                (now, batch_id),
            )
            if result.rowcount == 1:
                self._try_record_style_event(
                    connection, batch_id, "cancel_requested", status="cancelling"
                )
        return result.rowcount == 1

    def mark_batch_paused(self, batch_id: str, error_message: str = "") -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'paused', error_message = ?, updated_at = ?, finished_at = ''
                   WHERE batch_id = ? AND status = 'pausing'""",
                (_safe_error(error_message), now, batch_id),
            )

    def mark_batch_cancelled(self, batch_id: str, error_message: str = "") -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'cancelled', error_message = ?, updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND status = 'cancelling'""",
                (_safe_error(error_message), now, now, batch_id),
            )

    def resume_paused_batch(self, batch_id: str) -> bool:
        """Move a paused batch back to queued so it can be resubmitted."""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'queued', error_message = '', updated_at = ?, finished_at = ''
                   WHERE batch_id = ? AND status = 'paused'""",
                (now, batch_id),
            )
        return result.rowcount == 1

    TERMINAL_BATCH_STATUSES = {"completed", "partial_failure", "failed", "cancelled"}

    # 账本状态（027）：非终态行不允许随批次删除；终态行只写 batch_deleted_at。
    BILLING_ACTIVE_STATUSES = (
        "intent",
        "authorized",
        "resume_claimed",
        "settling",
        "settlement_pending",
        "auth_required",
    )
    BILLING_TERMINAL_STATUSES = (
        "settled",
        "abandoned",
        "expired_released",
        "orphaned",
        "anomaly",
    )

    # asset 是内容寻址存储：同一 asset_id 可能被多个批次 / 模板 / 快照共用
    # （典型例子：复刻批次的「内部锚点模板」与目标白底图指向同一个 asset）。
    # 删资产前必须确认没有任何表再引用它，否则会撞
    # `sqlite3.IntegrityError: FOREIGN KEY constraint failed`（2026-10-08 实测）。
    # `reap_stale_local_cache` 的孤儿扫描复用同一份判定，改动时勿只改一处。
    _ASSET_IN_USE_PREDICATES = (
        "asset_id NOT IN (SELECT asset_id FROM pod_customization_templates)",
        "asset_id NOT IN (SELECT asset_id FROM pod_customization_template_snapshots)",
        "asset_id NOT IN (SELECT asset_id FROM pod_customization_template_views)",
        "asset_id NOT IN (SELECT pattern_asset_id FROM pod_customization_batch_items WHERE pattern_asset_id <> '')",
        "asset_id NOT IN (SELECT composite_asset_id FROM pod_customization_batch_items WHERE composite_asset_id <> '')",
        "asset_id NOT IN (SELECT pattern_asset_id FROM pod_customization_style_grid_results WHERE pattern_asset_id <> '')",
        "asset_id NOT IN (SELECT composite_asset_id FROM pod_customization_style_grid_results WHERE composite_asset_id <> '')",
        "asset_id NOT IN (SELECT grid_asset_id FROM pod_customization_generation_calls WHERE grid_asset_id <> '')",
        "asset_id NOT IN (SELECT grid_asset_id FROM pod_customization_group_sheets WHERE grid_asset_id <> '')",
        "asset_id NOT IN (SELECT pattern_asset_id FROM pod_customization_pattern_candidates WHERE pattern_asset_id <> '')",
        "asset_id NOT IN (SELECT source_asset_id FROM pod_customization_replica_batches WHERE source_asset_id <> '')",
        "asset_id NOT IN (SELECT asset_id FROM pod_customization_replica_targets)",
        # 识图快照长期保留（复刻/裂变的 A 图与 B 图），也直接引用资产表；
        # 少了这些谓词，孤儿清扫删到它们引用的图就会撞 FOREIGN KEY constraint failed。
        "asset_id NOT IN (SELECT source_asset_id FROM pod_customization_replica_analyses WHERE source_asset_id <> '')",
        "asset_id NOT IN (SELECT target_asset_id FROM pod_customization_replica_analyses WHERE target_asset_id <> '')",
        "asset_id NOT IN (SELECT source_asset_id FROM pod_customization_fission_analyses WHERE source_asset_id <> '')",
        "asset_id NOT IN (SELECT target_asset_id FROM pod_customization_fission_analyses WHERE target_asset_id <> '')",
        # 图案迁移方案按 A/B 缓存，也直接引用资产表。
        "asset_id NOT IN (SELECT source_asset_id FROM pod_customization_replica_transfer_plans WHERE source_asset_id <> '')",
        "asset_id NOT IN (SELECT target_asset_id FROM pod_customization_replica_transfer_plans WHERE target_asset_id <> '')",
    )

    # 「存储空间」手动清扫的可勾选分类（docs/POD-本地图片缓存与清理说明.md §8）。
    # 前三个是行级类别（同一个事务内按序执行），disk_orphans 是磁盘 ↔ DB 对账（service 层）。
    SWEEP_CATEGORY_PUBLISHED_RELEASE = "published_release"
    SWEEP_CATEGORY_TERMINAL_INTERMEDIATES = "terminal_intermediates"
    SWEEP_CATEGORY_UNREFERENCED_RESIDUE = "unreferenced_residue"
    SWEEP_CATEGORY_DISK_ORPHANS = "disk_orphans"
    SWEEP_ROW_CATEGORIES = (
        SWEEP_CATEGORY_PUBLISHED_RELEASE,
        SWEEP_CATEGORY_TERMINAL_INTERMEDIATES,
        SWEEP_CATEGORY_UNREFERENCED_RESIDUE,
    )
    SWEEP_CATEGORY_KEYS = SWEEP_ROW_CATEGORIES + (SWEEP_CATEGORY_DISK_ORPHANS,)

    # 已发布图床、且创建时间超窗的样式网格结果 —— 本地副本可释放（图床还有一份）。
    _PUBLISHED_STALE_RESULT_FILTER = """created_at < ?
        AND EXISTS (
            SELECT 1 FROM pod_customization_style_grid_publications AS p
            WHERE p.result_id = pod_customization_style_grid_results.result_id
              AND p.public_url <> ''
        )"""

    # 生命周期已结束、且超过保留窗的批次 —— 其中间图（网格图 / 候选图案）可解引用。
    # 注意：这里的终态集合与历史 reap SQL 保持一致（比 TERMINAL_BATCH_STATUSES
    # 多一个 settlement_pending），改动前先对齐产品语义。
    _STALE_TERMINAL_BATCH_FILTER = """batch_id IN (
            SELECT batch_id FROM pod_customization_batches
            WHERE status IN ('completed', 'partial_failure', 'failed', 'cancelled', 'settlement_pending')
              AND updated_at < ?
        )"""

    def delete_batch(self, batch_id: str, workspace_id: str, owner_user_id: str) -> list[str]:
        """Delete a terminal batch and return now-unused local asset paths.

        The owner-scoped lookup, terminal-state guard, billing-ledger cleanup
        and child cascade all happen in a single transaction. Returns the
        ``relative_path`` values whose files should be removed by the caller.
        """
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT status, template_id FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            if batch["status"] not in self.TERMINAL_BATCH_STATUSES:
                raise PodRepositoryError("仅已完成的 POD 批次可以删除", 409)

            asset_ids: set[str] = set()
            for column in ("pattern_asset_id", "composite_asset_id"):
                for table in ("pod_customization_batch_items", "pod_customization_style_grid_results"):
                    rows = connection.execute(
                        f"SELECT {column} FROM {table} WHERE batch_id = ?",
                        (batch_id,),
                    ).fetchall()
                    for row in rows:
                        if row[column]:
                            asset_ids.add(row[column])
            rows = connection.execute(
                "SELECT grid_asset_id FROM pod_customization_generation_calls WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            for row in rows:
                if row["grid_asset_id"]:
                    asset_ids.add(row["grid_asset_id"])
            rows = connection.execute(
                "SELECT grid_asset_id FROM pod_customization_group_sheets WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            for row in rows:
                if row["grid_asset_id"]:
                    asset_ids.add(row["grid_asset_id"])
            rows = connection.execute(
                "SELECT pattern_asset_id FROM pod_customization_pattern_candidates WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            for row in rows:
                if row["pattern_asset_id"]:
                    asset_ids.add(row["pattern_asset_id"])

            # 复刻批次：样图、目标图与内部锚点模板都要计入清理。
            replica_template_id: str | None = None
            replica_row = connection.execute(
                "SELECT source_asset_id FROM pod_customization_replica_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if replica_row is not None:
                if replica_row["source_asset_id"]:
                    asset_ids.add(replica_row["source_asset_id"])
                target_rows = connection.execute(
                    "SELECT asset_id FROM pod_customization_replica_targets WHERE batch_id = ?",
                    (batch_id,),
                ).fetchall()
                for row in target_rows:
                    if row["asset_id"]:
                        asset_ids.add(row["asset_id"])
                # 图案迁移方案按 A/B 缓存、不受批次外键约束：随该批次的资产对一起清掉，
                # 否则资产行永远被方案行引用，删除批次后文件也回收不了。
                # 方案可能被其他批次共用（同一 A/B 多次提交），只删不再被别的批次引用的行。
                if replica_row["source_asset_id"]:
                    connection.execute(
                        """DELETE FROM pod_customization_replica_transfer_plans
                           WHERE plan_id IN (
                               SELECT analysis_id FROM pod_customization_replica_targets
                               WHERE batch_id = ? AND analysis_id <> ''
                           )
                           AND plan_id NOT IN (
                               SELECT analysis_id FROM pod_customization_replica_targets
                               WHERE batch_id <> ? AND analysis_id <> ''
                           )""",
                        (batch_id, batch_id),
                    )
                replica_template_id = batch["template_id"]

            # 账本比批次活得久：只在批次行上记删除时间，绝不删 billing_runs。
            # 存在非终态（还在冻结/结算中）的 run 时拒绝删除，避免把未结清的钱丢掉。
            active_placeholders = ",".join("?" for _ in self.BILLING_ACTIVE_STATUSES)
            active = connection.execute(
                f"""SELECT 1 FROM pod_customization_billing_runs
                    WHERE batch_id = ? AND status IN ({active_placeholders}) LIMIT 1""",
                (batch_id, *self.BILLING_ACTIVE_STATUSES),
            ).fetchone()
            if active is not None:
                raise PodRepositoryError("批次仍在结算中", 409)
            now = _now()
            connection.execute(
                """UPDATE pod_customization_billing_runs
                   SET batch_deleted_at = ?, updated_at = ?
                   WHERE batch_id = ? AND batch_deleted_at = ''""",
                (now, now, batch_id),
            )
            connection.execute(
                "DELETE FROM pod_customization_batches WHERE batch_id = ?", (batch_id,)
            )
            if replica_template_id is not None:
                # 内部锚点模板/快照是本批次专属的隐藏结构，随批次一并删除。
                # 必须放在批次删除之后，避免批次行的 template_snapshot_id 外键先被解除前触发约束。
                connection.execute(
                    "DELETE FROM pod_customization_template_snapshots WHERE template_id = ?",
                    (replica_template_id,),
                )
                connection.execute(
                    "DELETE FROM pod_customization_templates WHERE template_id = ?",
                    (replica_template_id,),
                )
            return self._delete_assets_and_collect_files(connection, asset_ids)

    def reap_stale_local_cache(self, *, older_than_hours: int = 48) -> list[str]:
        """Clear stale local image cache older than the given window.

        Templates are never touched. Three row-level steps run in one transaction
        （与「存储空间」选择性清扫共用同一套分类实现）:
          - ``published_release``: style-grid results older than the window whose
            images were already published to the public image host (clear their
            local URL refs);
          - ``terminal_intermediates``: release intermediate grid/candidate assets
            of batches whose lifecycle has ended;
          - ``unreferenced_residue``: asset rows older than the window that no
            table references anymore.
        Returns ``relative_path`` values whose files should be removed on disk.
        """
        cutoff = self._sweep_cutoff(older_than_hours)
        with self._connect() as connection:
            released = self._sweep_published_release_tx(connection, cutoff=cutoff)
            intermediates = self._sweep_terminal_intermediates_tx(connection, cutoff=cutoff)
            residue = self._sweep_unreferenced_residue_tx(connection, cutoff=cutoff)
            return [*released, *intermediates, *residue]

    # ---- 选择性清扫（「存储空间」手动勾选回收，docs/POD-本地图片缓存与清理说明.md §8）----

    @staticmethod
    def _sweep_cutoff(older_than_hours: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(hours=older_than_hours)).isoformat(
            timespec="milliseconds"
        )

    def _sweep_published_release_tx(
        self, connection: sqlite3.Connection, *, cutoff: str
    ) -> list[str]:
        """已发布图床的旧结果图：解引用 → 删除因此失去全部引用的资产行。"""
        rows = connection.execute(
            f"""SELECT pattern_asset_id, composite_asset_id
                FROM pod_customization_style_grid_results
                WHERE {self._PUBLISHED_STALE_RESULT_FILTER}""",
            (cutoff,),
        ).fetchall()
        captured = {
            value
            for row in rows
            for value in (row["pattern_asset_id"], row["composite_asset_id"])
            if value
        }
        if not captured:
            return []
        connection.execute(
            f"""UPDATE pod_customization_style_grid_results
                SET pattern_asset_id = '', composite_asset_id = ''
                WHERE {self._PUBLISHED_STALE_RESULT_FILTER}""",
            (cutoff,),
        )
        captured -= self._collect_trial_asset_ids(connection)
        return self._delete_assets_and_collect_files(
            connection, captured, created_before=cutoff
        )

    def _sweep_terminal_intermediates_tx(
        self, connection: sqlite3.Connection, *, cutoff: str
    ) -> list[str]:
        """已结束批次的中间图：解引用 → 删除因此失去全部引用的资产行。"""
        calls = connection.execute(
            f"""SELECT grid_asset_id FROM pod_customization_generation_calls
                WHERE grid_asset_id <> '' AND {self._STALE_TERMINAL_BATCH_FILTER}""",
            (cutoff,),
        ).fetchall()
        candidates = connection.execute(
            f"""SELECT pattern_asset_id FROM pod_customization_pattern_candidates
                WHERE pattern_asset_id <> '' AND {self._STALE_TERMINAL_BATCH_FILTER}""",
            (cutoff,),
        ).fetchall()
        captured = {row["grid_asset_id"] for row in calls if row["grid_asset_id"]}
        captured |= {row["pattern_asset_id"] for row in candidates if row["pattern_asset_id"]}
        if not captured:
            return []
        for statement in (
            f"""UPDATE pod_customization_generation_calls
                SET grid_asset_id = ''
                WHERE grid_asset_id <> '' AND {self._STALE_TERMINAL_BATCH_FILTER}""",
            f"""UPDATE pod_customization_pattern_candidates
                SET pattern_asset_id = ''
                WHERE pattern_asset_id <> '' AND {self._STALE_TERMINAL_BATCH_FILTER}""",
        ):
            connection.execute(statement, (cutoff,))
        captured -= self._collect_trial_asset_ids(connection)
        return self._delete_assets_and_collect_files(
            connection, captured, created_before=cutoff
        )

    def _sweep_unreferenced_residue_tx(
        self, connection: sqlite3.Connection, *, cutoff: str
    ) -> list[str]:
        """历史无引用残留：超窗且没有任何表引用的资产行（连带其无主文件）。"""
        protected = self._collect_trial_asset_ids(connection)
        guards = " AND ".join(self._ASSET_IN_USE_PREDICATES)
        rows = connection.execute(
            f"""SELECT asset_id FROM pod_customization_assets
                WHERE kind <> 'template'
                  AND created_at < ?
                  AND {guards}""",
            (cutoff,),
        ).fetchall()
        orphaned = {row["asset_id"] for row in rows if row["asset_id"] not in protected}
        return self._delete_assets_and_collect_files(
            connection, orphaned, created_before=cutoff
        )

    def sweep_selected_categories(
        self, *, categories: Sequence[str], older_than_hours: int = 48
    ) -> dict[str, list[str]]:
        """按选中的行级分类执行清扫（单事务），返回各分类可释放的文件路径。

        未选中的分类一步都不执行；分类间存在共享引用时，资产会归属到
        「最后一个解除引用的分类」，保证各分类释放量合计与全量清扫一致。
        """
        handlers = {
            self.SWEEP_CATEGORY_PUBLISHED_RELEASE: self._sweep_published_release_tx,
            self.SWEEP_CATEGORY_TERMINAL_INTERMEDIATES: self._sweep_terminal_intermediates_tx,
            self.SWEEP_CATEGORY_UNREFERENCED_RESIDUE: self._sweep_unreferenced_residue_tx,
        }
        selected = [key for key in self.SWEEP_ROW_CATEGORIES if key in set(categories)]
        freed: dict[str, list[str]] = {}
        if not selected:
            return freed
        cutoff = self._sweep_cutoff(older_than_hours)
        with self._connect() as connection:
            for key in selected:
                freed[key] = handlers[key](connection, cutoff=cutoff)
        return freed

    def preview_selected_categories(self, *, older_than_hours: int = 48) -> dict[str, list[str]]:
        """选择性清扫的预览：在**只回滚的事务**里跑与执行完全相同的逻辑。

        每个分类独立试算（各自一个回滚事务）：报出的数量 = 该分类单独执行时的
        释放量。因为与执行共用同一段 tx 实现（不是另一套查询），预览与执行按
        构造一致，不给两套写法留漂移空间。
        """
        handlers = (
            (self.SWEEP_CATEGORY_PUBLISHED_RELEASE, self._sweep_published_release_tx),
            (self.SWEEP_CATEGORY_TERMINAL_INTERMEDIATES, self._sweep_terminal_intermediates_tx),
            (self.SWEEP_CATEGORY_UNREFERENCED_RESIDUE, self._sweep_unreferenced_residue_tx),
        )
        cutoff = self._sweep_cutoff(older_than_hours)
        preview: dict[str, list[str]] = {}
        for key, handler in handlers:
            with self._connect_preview() as connection:
                preview[key] = handler(connection, cutoff=cutoff)
        return preview

    @contextmanager
    def _connect_preview(self) -> Iterator[sqlite3.Connection]:
        """``_connect`` 的「试算后回滚」版：选择性清扫预览专用。

        预览复用执行路径的同一段事务逻辑（解引用 + 删行），跑完一律回滚——
        保证「扫描报出的量」与「执行真正释放的量」不会出现两套实现漂移。
        """
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
        finally:
            connection.rollback()
            connection.close()

    def list_asset_relative_paths(self) -> set[str]:
        """All registered asset paths (deduplicated).

        手动缓存清扫的「磁盘 ↔ DB 对账」以此为白名单：不在此集合里的文件没有任何
        资产行引用（内容寻址下同一路径可能被多行共享，按集合判断即可）。
        """

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT relative_path FROM pod_customization_assets"
            ).fetchall()
        return {str(row["relative_path"]) for row in rows if row["relative_path"]}

    @staticmethod
    def _collect_trial_asset_ids(connection: sqlite3.Connection) -> set[str]:
        """Collect asset ids stored as JSON on direct-listing trials."""
        asset_ids: set[str] = set()
        rows = connection.execute(
            """SELECT grid_attempt_asset_ids_json, panel_asset_ids_json
               FROM pod_customization_direct_listing_trials"""
        ).fetchall()
        for row in rows:
            for raw in (row["grid_attempt_asset_ids_json"], row["panel_asset_ids_json"]):
                try:
                    data = json.loads(raw or "{}")
                except (TypeError, ValueError):
                    continue
                values = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
                for value in values:
                    if isinstance(value, str) and value:
                        asset_ids.add(value)
        return asset_ids

    @classmethod
    def _delete_assets_and_collect_files(
        cls,
        connection: sqlite3.Connection,
        asset_ids: set[str],
        *,
        created_before: str | None = None,
    ) -> list[str]:
        """Delete non-template asset rows and return deduplicated unused paths.

        只删「已无任何表引用」的资产：asset 是内容寻址存储，同一 asset_id 可能被
        其它批次 / 模板 / 快照共用，硬删会撞 FOREIGN KEY constraint failed。

        ``created_before`` 非空时附加创建时间条件（选择性清扫按分类复用时，保持与
        历史 reap 相同的「超窗才删」口径）。
        """
        if not asset_ids:
            return []
        placeholders = ",".join("?" for _ in asset_ids)
        window_sql = " AND created_at < ?" if created_before is not None else ""
        params = tuple(asset_ids) + ((created_before,) if created_before is not None else ())
        guards = " AND ".join(cls._ASSET_IN_USE_PREDICATES)
        rows = connection.execute(
            f"""SELECT asset_id, relative_path FROM pod_customization_assets
                WHERE asset_id IN ({placeholders}) AND kind <> 'template' AND {guards}{window_sql}""",
            params,
        ).fetchall()
        if not rows:
            return []
        connection.execute(
            f"""DELETE FROM pod_customization_assets
                WHERE asset_id IN ({placeholders}) AND kind <> 'template' AND {guards}{window_sql}""",
            params,
        )
        relative_paths = {row["relative_path"] for row in rows}
        unused: list[str] = []
        for path in relative_paths:
            remaining = connection.execute(
                "SELECT COUNT(*) FROM pod_customization_assets WHERE relative_path = ?",
                (path,),
            ).fetchone()[0]
            if remaining == 0:
                unused.append(path)
        return unused

    def claim_style_title(
        self,
        batch_id: str,
        style_index: int,
        *,
        style_task_id: str | None = None,
        allow_billing_resume: bool = False,
        execution_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Atomically start a title attempt, optionally replacing its image task identity."""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET style_task_id = CASE WHEN ? IS NULL THEN style_task_id ELSE ? END,
                       status = 'generating', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                       error_message = '', started_at = ?, finished_at = '', updated_at = ?
                   WHERE batch_id = ? AND style_index = ?
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)
                     AND (status IN ('queued', 'completed', 'failed')
                          OR (? = 1 AND status = 'generating'))""",
                (
                    style_task_id,
                    style_task_id,
                    now,
                    now,
                    batch_id,
                    style_index,
                    execution_epoch,
                    batch_id,
                    execution_epoch,
                    int(allow_billing_resume),
                ),
            )
            row = connection.execute(
                "SELECT * FROM pod_customization_style_titles WHERE batch_id = ? AND style_index = ?",
                (batch_id, style_index),
            ).fetchone()
            if result.rowcount != 1 or row is None:
                if execution_epoch is not None:
                    self._raise_if_execution_expired(connection, batch_id, execution_epoch)
                raise PodRepositoryError("POD style title is not available for generation", 409)
            connection.execute(
                "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                (batch_id, style_index),
            )
            self._try_record_style_event(
                connection, batch_id, "style_title_status",
                style_index=style_index, status="generating",
            )
        return self._decode_title_row(row)

    def claim_title_regeneration(
        self, batch_id: str, style_index: int, workspace_id: str, owner_user_id: str
    ) -> dict[str, Any]:
        now = _now()
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT status FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            required_images = self._title_image_requirement_for(connection, batch_id)
            ready_images = int(connection.execute(
                """SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                   INNER JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.style_index = ?
                     AND results.status = 'completed' AND publications.public_url <> ''
                     AND results.variant_index BETWEEN 1 AND ?""",
                (batch_id, style_index, required_images),
            ).fetchone()[0])
            if ready_images != required_images:
                if required_images == 4:
                    raise PodRepositoryError(
                        "all four public POD images are required before regenerating a title", 409
                    )
                raise PodRepositoryError(
                    f"请先把当前款式的 {required_images} 张图全部生成并发布，再重新生成标题", 409
                )
            batch_claim = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = 'generating_titles', error_message = '', updated_at = ?, finished_at = '',
                       last_progress_at = ?, execution_epoch = execution_epoch + 1
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status IN ('completed', 'partial_failure', 'failed', 'cancelled', 'settlement_pending')""",
                (now, now, batch_id, workspace_id, owner_user_id),
            )
            if batch_claim.rowcount != 1:
                raise PodRepositoryError("POD batch must settle before regenerating its title", 409)
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET status = 'generating', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                       error_message = '', started_at = ?, finished_at = '', updated_at = ?
                   WHERE batch_id = ? AND style_index = ? AND style_task_id <> ''
                     AND status IN ('failed', 'completed')""",
                (now, now, batch_id, style_index),
            )
            if result.rowcount != 1:
                raise PodRepositoryError("POD style title is not available for regeneration", 409)
            connection.execute(
                "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                (batch_id, style_index),
            )
            row = connection.execute(
                "SELECT * FROM pod_customization_style_titles WHERE batch_id = ? AND style_index = ?",
                (batch_id, style_index),
            ).fetchone()
            self._try_record_style_event(
                connection, batch_id, "style_title_regenerate",
                style_index=style_index, status="generating",
            )
        if row is None:
            raise PodRepositoryError("POD style title is not available for regeneration", 409)
        return self._decode_title_row(row)

    def finish_style_title(
        self,
        batch_id: str,
        style_index: int,
        title_result: dict[str, Any],
        *,
        workspace_id: str | None = None,
        owner_user_id: str | None = None,
        style_copy: dict[str, Any] | None = None,
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        title = str(title_result.get("title") or "").strip()
        normalized = _normalize_title(str(title_result.get("normalized_title") or title)) or None
        visual_tags = {
            "visual_theme": str(title_result.get("visual_theme") or ""),
            "motif_keywords": list(title_result.get("motif_keywords") or ()),
            "color_keywords": list(title_result.get("color_keywords") or ()),
            "visual_signature": str(title_result.get("visual_signature") or ""),
        }
        copy_values = None
        if style_copy is not None:
            if workspace_id is None or owner_user_id is None:
                raise ValueError("workspace and owner are required when finishing listing copy")
            copy_values = self._style_copy_values(
                style_copy.get("title"), style_copy.get("english_title"), style_copy.get("description")
            )
        with self._connect() as connection:
            if copy_values is not None:
                self._require_owned_style(
                    connection, batch_id, workspace_id, owner_user_id, style_index
                )
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET status = 'completed', source = 'ai', title = ?, normalized_title = ?,
                       visual_tags_json = ?, model = ?, prompt_version = ?, attempt_count = ?,
                       error_message = '', updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND style_index = ? AND status = 'generating'
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)""",
                (
                    title,
                    normalized,
                    json.dumps(visual_tags),
                    str(title_result.get("model") or ""),
                    str(title_result.get("prompt_version") or ""),
                    int(title_result.get("attempt_count") or 0),
                    now,
                    now,
                    batch_id,
                    style_index,
                    execution_epoch,
                    batch_id,
                    execution_epoch,
                ),
            )
            if result.rowcount != 1:
                if execution_epoch is not None:
                    self._raise_if_execution_expired(connection, batch_id, execution_epoch)
                raise PodRepositoryError("POD style title generation is not active", 409)
            if copy_values is not None:
                self._upsert_style_copy_record(
                    connection, batch_id, style_index, values=copy_values, now=now
                )
                # A missing row is left by whole-style regeneration.  Keep an
                # explicit row untouched so title-only regeneration preserves
                # the user's existing export choice.
                connection.execute(
                    """INSERT INTO pod_customization_style_export_selection
                       (batch_id, style_index, selected, updated_at)
                       SELECT ?, ?, 1, ?
                       WHERE NOT EXISTS (
                         SELECT 1 FROM pod_customization_style_export_selection
                         WHERE batch_id = ? AND style_index = ?
                       )""",
                    (batch_id, style_index, now, batch_id, style_index),
                )
            self._try_record_style_event(
                connection, batch_id, "style_title_status",
                style_index=style_index, status="completed",
            )

    @staticmethod
    def title_image_requirement(mode: str, generation_meta: Mapping[str, Any] | None) -> int:
        """保存/重生标题时要求的「已发布成图」张数。

        全定制与半定制固定 4 格；自由定制按建批时冻结的点数（4–6）走，
        否则 5、6 张的批次永远过不了「必须四张」的老口径。
        """
        if str(mode or "") != "free":
            return 4
        return max(1, min(int((generation_meta or {}).get("free_target_count") or 1), 6))

    def _title_image_requirement_for(self, connection: Any, batch_id: str) -> int:
        """从批次行取 mode/点数，换算标题要求的图数。"""
        row = connection.execute(
            """SELECT mode, generation_meta_json FROM pod_customization_batches
               WHERE batch_id = ?""",
            (batch_id,),
        ).fetchone()
        if row is None:
            raise PodRepositoryError("POD batch not found", 404)
        try:
            meta = json.loads(str(row["generation_meta_json"] or "") or "{}")
        except (TypeError, ValueError):
            meta = {}
        return self.title_image_requirement(str(row["mode"] or ""), meta)

    def complete_manual_title(
        self,
        batch_id: str,
        style_index: int,
        title: str,
        workspace_id: str,
        owner_user_id: str,
    ) -> dict[str, Any]:
        """Atomically replace a finished title with a user-entered value.

        Manual titles bypass AI copy validation and cross-style deduplication:
        ``normalized_title`` stays NULL so the unique index cannot reject two
        styles sharing the same user text.  Only titles that already reached a
        terminal state (completed or failed) with all four public images are
        eligible; no provider call or billing record is created.
        """
        clean = str(title or "").strip()
        if not clean:
            raise ValueError("manual title is required")
        now = _now()
        with self._connect() as connection:
            self._require_owned_style(connection, batch_id, workspace_id, owner_user_id, style_index)
            required_images = self._title_image_requirement_for(connection, batch_id)
            ready_images = int(connection.execute(
                """SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                   INNER JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.style_index = ?
                     AND results.status = 'completed' AND publications.public_url <> ''""",
                (batch_id, style_index),
            ).fetchone()[0])
            if ready_images != required_images:
                if required_images == 4:
                    raise PodRepositoryError(
                        "all four public POD images are required before saving a manual title", 409
                    )
                raise PodRepositoryError(
                    f"请先把当前款式的 {required_images} 张图全部生成并发布，再保存标题", 409
                )
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET status = 'completed', source = 'manual', title = ?, normalized_title = NULL,
                       visual_tags_json = '{}', model = '', prompt_version = '',
                       attempt_count = 0, error_message = '', updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND style_index = ? AND status IN ('completed', 'failed')""",
                (clean, now, now, batch_id, style_index),
            )
            if result.rowcount != 1:
                raise PodRepositoryError("POD style title is not in a finished state", 409)
            self._upsert_style_copy_record(
                connection,
                batch_id,
                style_index,
                values=self._style_copy_values(clean, clean, clean),
                now=now,
            )
            row = connection.execute(
                "SELECT * FROM pod_customization_style_titles WHERE batch_id = ? AND style_index = ?",
                (batch_id, style_index),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD style title not found", 404)
        return self._decode_title_row(row)

    def fail_style_title(
        self,
        batch_id: str,
        style_index: int,
        error_message: str,
        *,
        style_task_id: str | None = None,
        attempt_count: int = 0,
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET style_task_id = CASE WHEN ? IS NULL THEN style_task_id ELSE ? END,
                       status = 'failed', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', attempt_count = ?, error_message = ?,
                       updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND style_index = ? AND status IN ('queued', 'generating')
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)""",
                (
                    style_task_id,
                    style_task_id,
                    max(0, int(attempt_count)),
                    _safe_error(error_message),
                    now,
                    now,
                    batch_id,
                    style_index,
                    execution_epoch,
                    batch_id,
                    execution_epoch,
                ),
            )
            if result.rowcount == 1:
                self._try_record_style_event(
                    connection, batch_id, "style_title_status",
                    style_index=style_index, status="failed", error=error_message,
                )
        if result.rowcount != 1:
            if execution_epoch is not None:
                with self._connect() as check_connection:
                    self._raise_if_execution_expired(check_connection, batch_id, execution_epoch)
            raise PodRepositoryError("POD style title generation is not active", 409)

    def fail_unready_titles(
        self, batch_id: str, error_message: str, *, execution_epoch: int | None = None
    ) -> int:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_titles AS titles
                   SET style_task_id = CASE WHEN style_task_id = '' THEN COALESCE(
                           (SELECT calls.call_id FROM pod_customization_generation_calls AS calls
                            WHERE calls.batch_id = titles.batch_id
                              AND calls.call_index = titles.style_index
                            ORDER BY calls.created_at DESC, calls.rowid DESC LIMIT 1),
                           style_task_id
                       ) ELSE style_task_id END,
                       status = 'failed', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', error_message = ?, updated_at = ?, finished_at = ?
                   WHERE titles.batch_id = ? AND titles.status IN ('queued', 'generating')
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)
                     AND (SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                          INNER JOIN pod_customization_style_grid_publications AS publications
                            ON publications.result_id = results.result_id
                          WHERE results.batch_id = titles.batch_id
                            AND results.style_index = titles.style_index
                            AND results.status = 'completed'
                            AND publications.public_url <> '') <> 4""",
                (_safe_error(error_message), now, now, batch_id, execution_epoch, batch_id, execution_epoch),
            )
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
        return int(result.rowcount or 0)

    def fail_orphaned_complete_titles(
        self, batch_id: str, error_message: str, *, execution_epoch: int | None = None
    ) -> int:
        """Close titles that were left ``queued`` after their four images finished.

        A style whose four public images are complete but whose title stayed
        ``queued`` with no assigned task (``style_task_id = ''``) was never
        submitted: the image pipeline skipped it (no planned provider title
        call) and ``fail_unready_titles`` skips it too (its image count is 4).
        Such a row is neither completed nor failed, so no retry path can ever
        recover it.  Mark it failed (carrying the style's generation call id as
        the title task id so batch title retries accept it) to make it retryable.
        """
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_titles AS titles
                   SET style_task_id = CASE WHEN style_task_id = '' THEN COALESCE(
                           (SELECT calls.call_id FROM pod_customization_generation_calls AS calls
                            WHERE calls.batch_id = titles.batch_id
                              AND calls.call_index = titles.style_index
                            ORDER BY calls.created_at DESC, calls.rowid DESC LIMIT 1),
                           style_task_id
                       ) ELSE style_task_id END,
                       status = 'failed', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', error_message = ?, updated_at = ?, finished_at = ?
                   WHERE titles.batch_id = ? AND titles.status = 'queued'
                     AND titles.style_task_id = ''
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)
                     AND (SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                          INNER JOIN pod_customization_style_grid_publications AS publications
                            ON publications.result_id = results.result_id
                          WHERE results.batch_id = titles.batch_id
                            AND results.style_index = titles.style_index
                            AND results.status = 'completed'
                            AND publications.public_url <> '') = 4""",
                (_safe_error(error_message), now, now, batch_id, execution_epoch, batch_id, execution_epoch),
            )
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
        return int(result.rowcount or 0)

    def fail_pending_titles(self, batch_id: str, error_message: str) -> int:
        """Close every title attempt that cannot outlive a cancelled batch."""
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET status = 'failed', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', error_message = ?, updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                (_safe_error(error_message), now, now, batch_id),
            )
        return int(result.rowcount or 0)

    def accepted_style_titles(self, batch_id: str, *, exclude_style_index: int | None = None) -> tuple[str, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT title FROM pod_customization_style_titles
                   WHERE batch_id = ? AND status = 'completed' AND title <> ''
                     AND (? IS NULL OR style_index <> ?)
                   ORDER BY style_index""",
                (batch_id, exclude_style_index, exclude_style_index),
            ).fetchall()
        return tuple(str(row["title"]) for row in rows)

    def get_style_title_context(self, batch_id: str, style_index: int) -> dict[str, Any]:
        batch = self.get_batch_internal(batch_id)
        title = next((row for row in batch["style_titles"] if row["style_index"] == style_index), None)
        lifestyle = next(
            (
                row for row in batch["items"]
                if row.get("style_index") == style_index and row.get("role") == "lifestyle"
                and row.get("status") == "completed" and row.get("public_url")
            ),
            None,
        )
        if title is None:
            raise PodRepositoryError("POD style title not found", 404)
        if lifestyle is None or not lifestyle.get("pattern_asset_id"):
            raise PodRepositoryError("POD style lifestyle image is unavailable", 409)
        return {"batch": batch, "title": title, "lifestyle": lifestyle}

    def settle_batch_by_listing_readiness(self, batch_id: str, error_message: str = "", *, execution_epoch: int | None = None) -> str:
        """Set a new title-aware batch terminal status while retaining legacy semantics."""
        now = _now()
        with self._connect() as connection:
            title_count = int(connection.execute(
                "SELECT COUNT(*) FROM pod_customization_style_titles WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()[0])
            if title_count == 0:
                counts = connection.execute(
                    "SELECT requested_count, completed_count, failed_count FROM pod_customization_batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if counts is None:
                    raise PodRepositoryError("POD batch not found", 404)
                # 对齐总数（2026-10-15）：还有条目没处理完的批次不得判「完成」——此前仅按
                # failed_count==0 判定，会把「未跑完」的批次洗成 completed（同 product_processing
                # 已修的判定漏洞）。未跑完的最多判 partial_failure/failed，保持结算即终态语义。
                status = (
                    "completed"
                    if counts["failed_count"] == 0
                    and int(counts["completed_count"]) >= int(counts["requested_count"])
                    else ("partial_failure" if counts["completed_count"] else "failed")
                )
            else:
                active_count = int(connection.execute(
                    """SELECT COUNT(*) FROM pod_customization_style_titles
                       WHERE batch_id = ? AND status = 'generating'""",
                    (batch_id,),
                ).fetchone()[0])
                if active_count:
                    result = connection.execute(
                        """UPDATE pod_customization_batches
                           SET status = 'generating_titles', error_message = '', updated_at = ?, finished_at = ''
                           WHERE batch_id = ?
                             AND (? IS NULL OR execution_epoch = ?)""",
                        (now, batch_id, execution_epoch, execution_epoch),
                    )
                    if result.rowcount != 1 and execution_epoch is not None:
                        self._raise_if_execution_expired(connection, batch_id, execution_epoch)
                    return "generating_titles"
                ready_count = int(connection.execute(
                    """SELECT COUNT(*) FROM pod_customization_style_titles AS titles
                       WHERE titles.batch_id = ? AND titles.status = 'completed'
                         AND EXISTS (
                           SELECT 1 FROM pod_customization_style_copy AS copies
                           WHERE copies.batch_id = titles.batch_id
                             AND copies.style_index = titles.style_index
                             AND TRIM(copies.title) <> ''
                             AND TRIM(copies.english_title) <> ''
                             AND TRIM(copies.description) <> ''
                         )
                         AND (SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                              INNER JOIN pod_customization_style_grid_publications AS publications
                                ON publications.result_id = results.result_id
                              WHERE results.batch_id = titles.batch_id
                                AND results.style_index = titles.style_index
                                AND results.status = 'completed'
                                AND publications.public_url <> '') = 4""",
                    (batch_id,),
                ).fetchone()[0])
                requested = connection.execute(
                    "SELECT requested_count FROM pod_customization_batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if requested is None:
                    raise PodRepositoryError("POD batch not found", 404)
                status = "completed" if ready_count == int(requested["requested_count"]) else (
                    "partial_failure" if ready_count else "failed"
                )
            result = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = ?, error_message = ?, updated_at = ?, finished_at = ? WHERE batch_id = ?
                     AND (? IS NULL OR execution_epoch = ?)""",
                (status, _safe_error(error_message), now, now, batch_id, execution_epoch, execution_epoch),
            )
            if result.rowcount != 1:
                if execution_epoch is not None:
                    self._raise_if_execution_expired(connection, batch_id, execution_epoch)
                raise PodRepositoryError("POD batch not found", 404)
            try:
                business_logger("pod_processing").warning(
                    "批次自动结算置终态 | batch_id=%s | status=%s | error=%s",
                    batch_id, status, _safe_error(error_message)[:120],
                )
            except Exception:  # noqa: BLE001
                pass
        return status

    def reconcile_stale_generating_titles(self, batch_id: str) -> bool:
        """Close an abandoned title phase only after all provider work is terminal.

        A worker exception can leave a title in ``generating`` after every image
        result and billing outcome has already settled.  That state cannot make
        progress on its own, so it must become a retryable terminal batch.
        """
        now = _now()
        message = "POD worker exited before title completion"
        with self._connect() as connection:
            batch = connection.execute(
                "SELECT requested_count, status FROM pod_customization_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if batch is None or batch["status"] != "generating_titles":
                return False
            unfinished_images = int(connection.execute(
                """SELECT COUNT(*) FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND status NOT IN ('completed', 'failed')""",
                (batch_id,),
            ).fetchone()[0])
            settled_images = int(connection.execute(
                "SELECT COUNT(*) FROM pod_customization_style_grid_results WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()[0])
            active_calls = int(connection.execute(
                """SELECT COUNT(*) FROM pod_customization_billing_outcomes AS outcomes
                   INNER JOIN pod_customization_billing_runs AS runs ON runs.run_id = outcomes.run_id
                   WHERE runs.batch_id = ? AND outcomes.status IN ('planned', 'started')""",
                (batch_id,),
            ).fetchone()[0])
            active_titles = int(connection.execute(
                """SELECT COUNT(*) FROM pod_customization_style_titles
                   WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                (batch_id,),
            ).fetchone()[0])
            if (
                not active_titles
                or unfinished_images
                or settled_images != int(batch["requested_count"]) * 4
                or active_calls
            ):
                return False
            connection.execute(
                """UPDATE pod_customization_style_titles
                   SET status = 'failed', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', error_message = ?, updated_at = ?, finished_at = ?
                   WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                (message, now, now, batch_id),
            )
        try:
            business_logger("pod_processing").warning(
                "批次标题段卡死收敛 | batch_id=%s | %s", batch_id, message,
            )
        except Exception:  # noqa: BLE001
            pass
        self.settle_batch_by_listing_readiness(batch_id)
        return True

    def create_generation_call(
        self,
        batch: dict[str, Any],
        *,
        call_kind: str,
        call_index: int,
        prompt_snapshot: str | None = None,
    ) -> dict[str, Any]:
        call_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            if int(call_index) <= 0:
                # (batch_id, call_kind, call_index) 唯一；自由定制的重生成会重复使用同一槽位，
                # 由这里自增分配，避免撞唯一键。
                next_index = connection.execute(
                    """SELECT COALESCE(MAX(call_index), 0) + 1
                       FROM pod_customization_generation_calls
                       WHERE batch_id = ? AND call_kind = ?""",
                    (batch["batch_id"], call_kind),
                ).fetchone()[0]
                call_index = int(next_index)
            connection.execute(
                """INSERT INTO pod_customization_generation_calls
                   (call_id, batch_id, workspace_id, owner_user_id, call_kind, call_index, status,
                    prompt_snapshot, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                (call_id, batch["batch_id"], batch["workspace_id"], batch["owner_user_id"], call_kind,
                 call_index, prompt_snapshot if prompt_snapshot is not None else batch["prompt_snapshot"], now),
            )
            if call_kind == "refill":
                connection.execute(
                    """UPDATE pod_customization_batches SET refill_call_count = refill_call_count + 1, updated_at = ?
                       WHERE batch_id = ?""",
                    (now, batch["batch_id"]),
                )
        return {"call_id": call_id, "call_kind": call_kind, "call_index": call_index}

    def get_or_create_generation_call(
        self,
        batch: dict[str, Any],
        *,
        call_kind: str,
        call_index: int,
        prompt_snapshot: str | None = None,
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM pod_customization_generation_calls
                   WHERE batch_id = ? AND call_kind = ? AND call_index = ?""",
                (batch["batch_id"], call_kind, call_index),
            ).fetchone()
        if row is not None:
            return dict(row)
        return self.create_generation_call(
            batch,
            call_kind=call_kind,
            call_index=call_index,
            prompt_snapshot=prompt_snapshot,
        )

    def billing_call_status(self, action_key: str, call_id: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT outcomes.status
                   FROM pod_customization_billing_outcomes AS outcomes
                   INNER JOIN pod_customization_billing_runs AS runs ON runs.run_id = outcomes.run_id
                   WHERE runs.action_key = ? AND outcomes.call_id = ?""",
                (action_key, call_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD billing call is not in the frozen plan", 409)
        return str(row["status"])

    def next_generation_call_index(self, batch_id: str, call_kind: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COALESCE(MAX(call_index), 0) + 1 FROM pod_customization_generation_calls
                   WHERE batch_id = ? AND call_kind = ?""",
                (batch_id, call_kind),
            ).fetchone()
        return int(row[0])

    def mark_generation_call_running(self, call_id: str, execution_epoch: int | None = None) -> None:
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_generation_calls SET status = 'running', started_at = ?
                   WHERE call_id = ? AND status = 'queued'
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = (SELECT batch_id FROM pod_customization_generation_calls
                                                          WHERE call_id = ?)) = ?)""",
                (_now(), call_id, execution_epoch, call_id, execution_epoch),
            )
            if result.rowcount != 1 and execution_epoch is not None:
                batch_row = connection.execute(
                    "SELECT batch_id FROM pod_customization_generation_calls WHERE call_id = ?", (call_id,)
                ).fetchone()
                if batch_row is not None:
                    self._raise_if_execution_expired(connection, batch_row["batch_id"], execution_epoch)

    def requeue_generation_call(self, call_id: str, execution_epoch: int | None = None) -> None:
        """Undo a local start which was stopped before the provider accepted it."""
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_generation_calls
                   SET status = 'queued', started_at = '', error_message = '', finished_at = ''
                   WHERE call_id = ? AND status = 'running' AND grid_asset_id = ''
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = (SELECT batch_id FROM pod_customization_generation_calls
                                                          WHERE call_id = ?)) = ?)""",
                (call_id, execution_epoch, call_id, execution_epoch),
            )
            if result.rowcount != 1 and execution_epoch is not None:
                batch_row = connection.execute(
                    "SELECT batch_id FROM pod_customization_generation_calls WHERE call_id = ?", (call_id,)
                ).fetchone()
                if batch_row is not None:
                    self._raise_if_execution_expired(connection, batch_row["batch_id"], execution_epoch)

    def finish_generation_call(
        self,
        call_id: str,
        *,
        status: str,
        grid_asset_id: str = "",
        error_message: str = "",
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            if execution_epoch is not None:
                result = connection.execute(
                    """UPDATE pod_customization_generation_calls
                       SET status = ?, grid_asset_id = ?, error_message = ?, finished_at = ?
                       WHERE call_id = ?
                         AND (SELECT execution_epoch FROM pod_customization_batches
                              WHERE batch_id = (SELECT batch_id FROM pod_customization_generation_calls
                                               WHERE call_id = ?)) = ?""",
                    (status, grid_asset_id, _safe_error(error_message), now, call_id, call_id, execution_epoch),
                )
                if result.rowcount == 0:
                    raise PodExecutionExpired(
                        f"generation call {call_id} write rejected: batch epoch has advanced"
                    )
            else:
                connection.execute(
                    """UPDATE pod_customization_generation_calls
                       SET status = ?, grid_asset_id = ?, error_message = ?, finished_at = ?
                       WHERE call_id = ?""",
                    (status, grid_asset_id, _safe_error(error_message), now, call_id),
                )

    def record_candidate(
        self,
        batch: dict[str, Any],
        *,
        call_id: str,
        grid_cell: int,
        status: str,
        rejection_reason: str,
        fingerprint: str,
        pattern_asset_id: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO pod_customization_pattern_candidates
                   (candidate_id, batch_id, call_id, workspace_id, owner_user_id, grid_cell, status,
                    rejection_reason, fingerprint, pattern_asset_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (uuid.uuid4().hex, batch["batch_id"], call_id, batch["workspace_id"], batch["owner_user_id"],
                 grid_cell, status, _safe_error(rejection_reason), fingerprint, pattern_asset_id, _now()),
            )

    def accept_candidate(
        self,
        batch: dict[str, Any],
        *,
        call_id: str,
        grid_cell: int,
        fingerprint: str,
        pattern_asset_id: str,
        composite_asset_id: str,
    ) -> dict[str, Any] | None:
        now = _now()
        with self._connect() as connection:
            item = connection.execute(
                """SELECT * FROM pod_customization_batch_items
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? AND status = 'queued'
                   ORDER BY item_index LIMIT 1""",
                (batch["batch_id"], batch["workspace_id"], batch["owner_user_id"]),
            ).fetchone()
            if item is None:
                connection.execute(
                    """INSERT INTO pod_customization_pattern_candidates
                       (candidate_id, batch_id, call_id, workspace_id, owner_user_id, grid_cell, status,
                        rejection_reason, fingerprint, pattern_asset_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'surplus', 'surplus', ?, ?, ?)""",
                    (uuid.uuid4().hex, batch["batch_id"], call_id, batch["workspace_id"], batch["owner_user_id"],
                     grid_cell, fingerprint, pattern_asset_id, now),
                )
                return None
            connection.execute(
                """UPDATE pod_customization_batch_items
                   SET status = 'completed', pattern_asset_id = ?, composite_asset_id = ?,
                       pattern_fingerprint = ?, error_message = '', updated_at = ?
                   WHERE item_id = ? AND status = 'queued'""",
                (pattern_asset_id, composite_asset_id, fingerprint, now, item["item_id"]),
            )
            connection.execute(
                """INSERT INTO pod_customization_pattern_candidates
                   (candidate_id, batch_id, call_id, workspace_id, owner_user_id, grid_cell, status,
                    rejection_reason, fingerprint, pattern_asset_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'accepted', '', ?, ?, ?)""",
                (uuid.uuid4().hex, batch["batch_id"], call_id, batch["workspace_id"], batch["owner_user_id"],
                 grid_cell, fingerprint, pattern_asset_id, now),
            )
            self._refresh_counts(connection, batch["batch_id"], now)
        return dict(item)

    def finish_style_grid_result(
        self,
        batch: dict[str, Any],
        *,
        style_index: int,
        variant_index: int,
        call_id: str,
        status: str,
        fingerprint: str = "",
        pattern_asset_id: str = "",
        composite_asset_id: str = "",
        role: str = "",
        public_url: str = "",
        error_message: str = "",
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = ?, pattern_asset_id = CASE WHEN ? <> '' THEN ? ELSE pattern_asset_id END,
                       composite_asset_id = CASE WHEN ? <> '' THEN ? ELSE composite_asset_id END,
                       pattern_fingerprint = CASE WHEN ? <> '' THEN ? ELSE pattern_fingerprint END,
                       scene_optimized = CASE WHEN ? <> '' THEN 0 ELSE scene_optimized END,
                       error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND style_index = ? AND variant_index = ?
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)""",
                (status, pattern_asset_id, pattern_asset_id, composite_asset_id, composite_asset_id,
                 fingerprint, fingerprint, pattern_asset_id, _safe_error(error_message), now,
                 batch["batch_id"], style_index, variant_index,
                 execution_epoch, batch["batch_id"], execution_epoch),
            )
            if result.rowcount != 1:
                if execution_epoch is not None:
                    self._raise_if_execution_expired(connection, batch["batch_id"], execution_epoch)
                raise PodRepositoryError("POD style result not found", 404)
            self._try_record_style_event(
                connection, batch["batch_id"], "style_grid_status",
                style_index=style_index, variant_index=variant_index,
                status=status, error=error_message,
            )
            row = connection.execute(
                """SELECT result_id FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND style_index = ? AND variant_index = ?""",
                (batch["batch_id"], style_index, variant_index),
            ).fetchone()
            if row is None:
                raise PodRepositoryError("POD style result not found", 404)
            if role or public_url:
                connection.execute(
                    """INSERT INTO pod_customization_style_grid_publications
                       (result_id, role, public_url, updated_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(result_id) DO UPDATE SET
                         role = excluded.role, public_url = excluded.public_url, updated_at = excluded.updated_at""",
                    (row["result_id"], role, public_url, now),
                )
            connection.execute(
                """INSERT INTO pod_customization_pattern_candidates
                   (candidate_id, batch_id, call_id, workspace_id, owner_user_id, grid_cell, status,
                    rejection_reason, fingerprint, pattern_asset_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (uuid.uuid4().hex, batch["batch_id"], call_id, batch["workspace_id"], batch["owner_user_id"],
                 variant_index, "accepted" if status == "completed" else "rejected",
                 _safe_error(error_message), fingerprint, pattern_asset_id, now),
            )
            self._refresh_counts(connection, batch["batch_id"], now, execution_epoch)

    def update_batch_spec_card(self, batch_id: str, spec_card_mapping: Mapping[str, Any] | None) -> bool:
        """把规格卡配置写回批次快照的 ``listing_fields_json.spec_card``（其余键原样保留）。

        方案 §10.3 D6：配置随批次冻结在既有 JSON 快照里，零 DB 迁移。返回是否命中批次。
        """

        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT listing_fields_json FROM pod_customization_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if row is None:
                return False
            try:
                listing_fields = json.loads(row["listing_fields_json"] or "{}")
            except (TypeError, ValueError):
                listing_fields = {}
            if not isinstance(listing_fields, dict):
                listing_fields = {}
            listing_fields["spec_card"] = (
                dict(spec_card_mapping) if spec_card_mapping is not None else None
            )
            connection.execute(
                """UPDATE pod_customization_batches SET listing_fields_json = ?, updated_at = ?
                   WHERE batch_id = ?""",
                (json.dumps(listing_fields, ensure_ascii=False), now, batch_id),
            )
        return True

    def update_replica_target_spec_card(
        self, batch_id: str, style_index: int, spec_card_mapping: Mapping[str, Any] | None
    ) -> bool:
        """复刻按款覆盖规格卡配置：只改该目标的 ``listing_fields_json.spec_card``。

        复刻每款规格卡独立，重印必须只更新被指定款，绝不改动整批镜像配置或别的款。
        返回是否命中该目标行。
        """

        index = int(style_index)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT listing_fields_json FROM pod_customization_replica_targets
                   WHERE batch_id = ? AND style_index = ?""",
                (batch_id, index),
            ).fetchone()
            if row is None:
                return False
            try:
                listing_fields = json.loads(row["listing_fields_json"] or "{}")
            except (TypeError, ValueError):
                listing_fields = {}
            if not isinstance(listing_fields, dict):
                listing_fields = {}
            listing_fields["spec_card"] = (
                dict(spec_card_mapping) if spec_card_mapping is not None else None
            )
            connection.execute(
                """UPDATE pod_customization_replica_targets
                   SET listing_fields_json = ? WHERE batch_id = ? AND style_index = ?""",
                (json.dumps(listing_fields, ensure_ascii=False), batch_id, index),
            )
        return True

    def list_spec_card_hero_targets(self, batch_id: str) -> list[dict[str, Any]]:
        """列出该批次已完成的 hero 结果（style_index + 结果/母版指针 + 当前发布 URL）。

        重印逐款替换 ``publications.public_url``；``pattern_asset_id`` 始终是干净母版。
        """

        with self._connect() as connection:
            rows = connection.execute(
                """SELECT results.style_index AS style_index,
                          results.result_id AS result_id,
                          results.pattern_asset_id AS pattern_asset_id,
                          COALESCE(publications.role, '') AS role,
                          COALESCE(publications.public_url, '') AS public_url
                   FROM pod_customization_style_grid_results AS results
                   LEFT JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.status = 'completed'
                     AND (COALESCE(publications.role, '') = 'hero'
                          OR (COALESCE(publications.role, '') = '' AND results.variant_index = 4))
                   ORDER BY results.style_index""",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_style_grid_publication(self, result_id: str, role: str, public_url: str) -> bool:
        """更新一格结果的发布指针（``result_id`` 主键 upsert，与 finish 里的写法一致）。

        返回是否命中该结果行；重印只改指针，绝不触碰母版资产。
        """

        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM pod_customization_style_grid_results WHERE result_id = ?",
                (result_id,),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                """INSERT INTO pod_customization_style_grid_publications
                   (result_id, role, public_url, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(result_id) DO UPDATE SET
                     role = excluded.role, public_url = excluded.public_url, updated_at = excluded.updated_at""",
                (result_id, role, public_url, now),
            )
        return True

    def fail_style_grid(
        self,
        batch: dict[str, Any],
        style_index: int,
        error_message: str,
        *,
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            if execution_epoch is not None:
                epoch_row = connection.execute(
                    "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
                    (batch["batch_id"],),
                ).fetchone()
                if epoch_row is not None and int(epoch_row["execution_epoch"]) != execution_epoch:
                    raise PodExecutionExpired(
                        f"fail_style_grid for style {style_index} rejected: batch epoch has advanced"
                    )
            connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND style_index = ?
                     AND status IN ('queued', 'generating_pattern', 'compositing')""",
                (_safe_error(error_message), now, batch["batch_id"], style_index),
            )
            self._refresh_counts(connection, batch["batch_id"], now, execution_epoch)

    def claim_group_sheet(
        self,
        group_id: str,
        role: str,
        *,
        attempt: int,
        prompt_snapshot: str,
        execution_epoch: int | None = None,
    ) -> dict[str, Any]:
        """把一张 sheet 置为 generating，并返回该轮实际使用的提示词。

        提示词在**首次执行时冻结**：已有快照（重启/续跑）原样复用，避免代码升级后
        用新提示词重画同一组，破坏与锚点的一致性。
        """
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT sheets.*, groups.batch_id AS batch_id
                   FROM pod_customization_group_sheets AS sheets
                   INNER JOIN pod_customization_style_groups AS groups
                     ON groups.group_id = sheets.group_id
                   WHERE sheets.group_id = ? AND sheets.role = ?""",
                (group_id, role),
            ).fetchone()
            if row is None:
                raise PodRepositoryError("POD column group sheet not found", 404)
            batch_id = str(row["batch_id"])
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
            frozen_prompt = str(row["prompt_snapshot"] or "")
            effective_prompt = frozen_prompt or str(prompt_snapshot or "")
            connection.execute(
                """UPDATE pod_customization_group_sheets
                   SET status = ?, attempt = ?, error_message = '',
                       prompt_snapshot = CASE WHEN prompt_snapshot = '' THEN ? ELSE prompt_snapshot END,
                       updated_at = ?
                   WHERE group_id = ? AND role = ?""",
                (SHEET_STATUS_GENERATING, int(attempt), effective_prompt, now, group_id, role),
            )
        return {
            "sheet_id": str(row["sheet_id"]),
            "group_id": group_id,
            "batch_id": batch_id,
            "role": role,
            "attempt": int(attempt),
            "prompt_snapshot": effective_prompt,
            "status": SHEET_STATUS_GENERATING,
        }

    def end_group_sheet(
        self,
        group_id: str,
        role: str,
        *,
        status: str,
        attempt: int,
        grid_asset_id: str = "",
        error_message: str = "",
        execution_epoch: int | None = None,
    ) -> None:
        """收尾一张 sheet：completed / failed，或退回 queued 等待同轮第二次尝试。"""
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT batch_id FROM pod_customization_style_groups WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if row is None:
                raise PodRepositoryError("POD column group not found", 404)
            batch_id = str(row["batch_id"])
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
            connection.execute(
                """UPDATE pod_customization_group_sheets
                   SET status = ?, attempt = ?, error_message = ?,
                       grid_asset_id = CASE WHEN ? <> '' THEN ? ELSE grid_asset_id END,
                       updated_at = ?
                   WHERE group_id = ? AND role = ?""",
                (status, int(attempt), _safe_error(error_message),
                 grid_asset_id, grid_asset_id, now, group_id, role),
            )

    def set_group_status(
        self,
        group_id: str,
        status: str,
        *,
        current_round: str = "",
        execution_epoch: int | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT batch_id FROM pod_customization_style_groups WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if row is None:
                raise PodRepositoryError("POD column group not found", 404)
            batch_id = str(row["batch_id"])
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
            connection.execute(
                """UPDATE pod_customization_style_groups
                   SET status = ?, current_round = ?, updated_at = ?, execution_epoch = ?
                   WHERE group_id = ?""",
                (
                    status,
                    str(current_round or ""),
                    now,
                    int(execution_epoch or 0),
                    group_id,
                ),
            )

    def fail_style_variant(
        self,
        batch: dict[str, Any],
        style_indices: Sequence[int],
        variant_index: int,
        error_message: str,
        *,
        execution_epoch: int | None = None,
    ) -> None:
        """只把指定变体（角色）在给定款上标记失败；其他角色继续交付。"""
        indices = tuple(int(index) for index in style_indices)
        if not indices:
            return
        now = _now()
        placeholders = ", ".join("?" for _ in indices)
        with self._connect() as connection:
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch["batch_id"], execution_epoch)
            connection.execute(
                f"""UPDATE pod_customization_style_grid_results
                    SET status = 'failed', error_message = ?, updated_at = ?
                    WHERE batch_id = ? AND variant_index = ?
                      AND style_index IN ({placeholders})
                      AND status IN ('queued', 'generating_pattern', 'compositing')""",
                (_safe_error(error_message), now, batch["batch_id"], int(variant_index), *indices),
            )
            self._refresh_counts(connection, batch["batch_id"], now, execution_epoch)

    def finalize_column_groups(
        self,
        batch_id: str,
        error_message: str,
        *,
        execution_epoch: int | None = None,
    ) -> None:
        """批次收尾：把未收敛的 sheet / 组置为失败态，避免 UI 一直显示「生成中」。"""
        now = _now()
        with self._connect() as connection:
            if execution_epoch is not None:
                self._raise_if_execution_expired(connection, batch_id, execution_epoch)
            connection.execute(
                """UPDATE pod_customization_group_sheets
                   SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND status IN ('queued', 'generating')""",
                (_safe_error(error_message), now, batch_id),
            )
            connection.execute(
                """UPDATE pod_customization_style_groups
                   SET status = CASE
                         WHEN EXISTS (
                           SELECT 1 FROM pod_customization_group_sheets AS sheets
                           WHERE sheets.group_id = pod_customization_style_groups.group_id
                             AND sheets.status = 'completed'
                         ) THEN 'partial_failure'
                         ELSE 'failed'
                       END,
                       current_round = '', updated_at = ?
                   WHERE batch_id = ?
                     AND status NOT IN ('completed', 'failed', 'partial_failure', 'cancelled')""",
                (now, batch_id),
            )

    def list_candidates(self, batch_id: str, workspace_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM pod_customization_pattern_candidates
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? ORDER BY created_at, rowid""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def accepted_fingerprints(self, batch_id: str) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT pattern_fingerprint FROM pod_customization_style_grid_results
                   WHERE batch_id = ? AND status = 'completed' AND pattern_fingerprint <> ''
                   ORDER BY style_index, variant_index"""
                if self._is_style_grid_batch(connection, batch_id) else
                """SELECT pattern_fingerprint FROM pod_customization_batch_items
                   WHERE batch_id = ? AND status = 'completed' AND pattern_fingerprint <> '' ORDER BY item_index""",
                (batch_id,),
            ).fetchall()
        return [row["pattern_fingerprint"] for row in rows]

    def fail_remaining_items(
        self,
        batch_id: str,
        message: str,
        *,
        execution_epoch: int | None = None,
    ) -> int:
        now = _now()
        with self._connect() as connection:
            if execution_epoch is not None:
                epoch_row = connection.execute(
                    "SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if epoch_row is not None and int(epoch_row["execution_epoch"]) != execution_epoch:
                    raise PodExecutionExpired(
                        f"fail_remaining_items rejected for batch {batch_id}: epoch has advanced"
                    )
            result = connection.execute(
                """UPDATE pod_customization_style_grid_results SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND status IN ('queued', 'generating_pattern', 'compositing')
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)"""
                if self._is_style_grid_batch(connection, batch_id) else
                """UPDATE pod_customization_batch_items SET status = 'failed', error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND status = 'queued'
                     AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches
                                        WHERE batch_id = ?) = ?)""",
                (_safe_error(message), now, batch_id, execution_epoch, batch_id, execution_epoch),
            )
            self._refresh_counts(connection, batch_id, now, execution_epoch)
        return int(result.rowcount or 0)

    def fail_all_items(
        self,
        batch_id: str,
        message: str,
        *,
        execution_epoch: int | None = None,
    ) -> int:
        """Fail every non-terminal item when the batch-wide grant is unusable."""
        now = _now()
        with self._connect() as connection:
            self._raise_if_execution_expired(connection, batch_id, execution_epoch) if execution_epoch is not None else None
            if self._is_style_grid_batch(connection, batch_id):
                result = connection.execute(
                    """UPDATE pod_customization_style_grid_results
                       SET status = 'failed', error_message = ?, updated_at = ?
                       WHERE batch_id = ?
                         AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?) = ?)""",
                    (_safe_error(message), now, batch_id, execution_epoch, batch_id, execution_epoch),
                )
            else:
                result = connection.execute(
                    """UPDATE pod_customization_batch_items
                       SET status = 'failed', error_message = ?, updated_at = ?
                       WHERE batch_id = ?
                         AND (? IS NULL OR (SELECT execution_epoch FROM pod_customization_batches WHERE batch_id = ?) = ?)""",
                    (_safe_error(message), now, batch_id, execution_epoch, batch_id, execution_epoch),
                )
            self._refresh_counts(connection, batch_id, now, execution_epoch)
        return int(result.rowcount or 0)

    def get_item(self, batch_id: str, item_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT results.result_id AS item_id,
                          ((results.style_index - 1) * 4 + results.variant_index) AS item_index,
                          results.style_index, results.variant_index, results.status,
                          results.pattern_asset_id, results.composite_asset_id,
                          results.pattern_fingerprint, results.scene_optimized, results.error_message,
                          results.created_at, results.updated_at,
                          COALESCE(publications.role, '') AS role,
                          COALESCE(publications.public_url, '') AS public_url
                   FROM pod_customization_style_grid_results AS results
                   LEFT JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.result_id = ?
                     AND results.workspace_id = ? AND results.owner_user_id = ?"""
                if self._is_style_grid_batch(connection, batch_id) else
                """SELECT *, item_index AS style_index, 1 AS variant_index FROM pod_customization_batch_items
                   WHERE batch_id = ? AND item_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, item_id, workspace_id, owner_user_id),
            ).fetchone()
        if row is None:
            raise PodRepositoryError("POD batch item not found", 404)
        return dict(row)

    def claim_scene_optimization(self, batch_id: str, item_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = 'optimizing_scene', error_message = '', updated_at = ?
                   WHERE batch_id = ? AND result_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status = 'completed' AND pattern_asset_id <> '' AND composite_asset_id <> ''"""
                if self._is_style_grid_batch(connection, batch_id) else
                """UPDATE pod_customization_batch_items SET status = 'optimizing_scene', error_message = '', updated_at = ?
                   WHERE batch_id = ? AND item_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status = 'completed' AND pattern_asset_id <> '' AND composite_asset_id <> ''""",
                (now, batch_id, item_id, workspace_id, owner_user_id),
            )
        if result.rowcount != 1:
            raise PodRepositoryError("only a completed POD item can optimize its scene", 409)
        return self.get_item(batch_id, item_id, workspace_id, owner_user_id)

    def claim_item_regeneration(self, batch_id: str, item_id: str, workspace_id: str, owner_user_id: str) -> dict[str, Any]:
        now = _now()
        with self._connect() as connection:
            batch = connection.execute(
                """SELECT status FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            if batch["status"] not in {"completed", "partial_failure", "failed", "cancelled", "settlement_pending"}:
                raise PodRepositoryError("POD batch must settle before regenerating one item", 409)
            result = connection.execute(
                """UPDATE pod_customization_batch_items
                   SET status = 'generating_pattern', error_message = '', updated_at = ?
                   WHERE batch_id = ? AND item_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status = 'failed'""",
                (now, batch_id, item_id, workspace_id, owner_user_id),
            )
        if result.rowcount != 1:
            raise PodRepositoryError("only a settled POD item can be regenerated", 409)
        return self.get_item(batch_id, item_id, workspace_id, owner_user_id)

    def claim_style_regeneration(
        self, batch_id: str, style_index: int, workspace_id: str, owner_user_id: str
    ) -> list[dict[str, Any]]:
        now = _now()
        with self._connect() as connection:
            if not self._is_style_grid_batch(connection, batch_id):
                raise PodRepositoryError("whole-style regeneration is only available for new POD batches", 409)
            batch = connection.execute(
                """SELECT status FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            if batch["status"] not in {"completed", "partial_failure", "failed", "cancelled", "settlement_pending"}:
                raise PodRepositoryError("POD batch must settle before regenerating one style", 409)
            result = connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = 'generating_pattern', error_message = '', updated_at = ?
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ? AND style_index = ?
                     AND status IN ('failed', 'completed')""",
                (now, batch_id, workspace_id, owner_user_id, style_index),
            )
            if result.rowcount != 4:
                raise PodRepositoryError("only a settled POD style can be regenerated", 409)
            self._try_record_style_event(
                connection, batch_id, "style_regenerate",
                style_index=style_index, status="generating_pattern",
            )
            title_reset = connection.execute(
                """UPDATE pod_customization_style_titles
                   SET style_task_id = '', status = 'queued', title = '', normalized_title = NULL,
                       visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                       error_message = '', started_at = '', finished_at = '', updated_at = ?
                   WHERE batch_id = ? AND style_index = ?""",
                (now, batch_id, style_index),
            )
            if title_reset.rowcount not in {0, 1}:
                raise PodRepositoryError("POD style title reset failed", 409)
            # Make this whole-style regeneration receive a fresh default
            # selection once new images and title/copy have completed.
            connection.execute(
                """DELETE FROM pod_customization_style_export_selection
                   WHERE batch_id = ? AND style_index = ?""",
                (batch_id, style_index),
            )
            self._refresh_counts(connection, batch_id, now)
            connection.execute(
                """UPDATE pod_customization_batches SET status = 'generating_patterns', updated_at = ?, error_message = '',
                       last_progress_at = ?, execution_epoch = execution_epoch + 1
                   WHERE batch_id = ?""", (now, now, batch_id)
            )
            rows = connection.execute(
                """SELECT results.result_id AS item_id,
                          ((results.style_index - 1) * 4 + results.variant_index) AS item_index,
                          results.style_index, results.variant_index, results.status,
                          results.pattern_asset_id, results.composite_asset_id,
                          results.pattern_fingerprint, results.scene_optimized, results.error_message,
                          results.created_at, results.updated_at,
                          COALESCE(publications.role, '') AS role,
                          COALESCE(publications.public_url, '') AS public_url
                   FROM pod_customization_style_grid_results AS results
                   LEFT JOIN pod_customization_style_grid_publications AS publications
                     ON publications.result_id = results.result_id
                   WHERE results.batch_id = ? AND results.style_index = ?
                   ORDER BY results.variant_index""", (batch_id, style_index)
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_batch_retry(
        self,
        batch_id: str,
        workspace_id: str,
        owner_user_id: str,
        *,
        image_style_indices: tuple[int, ...],
        title_style_indices: tuple[int, ...],
    ) -> None:
        """Atomically reserve selected terminal failures for one batch retry."""
        if not image_style_indices and not title_style_indices:
            raise PodRepositoryError("at least one failed POD style must be selected", 422)
        if (
            len(set(image_style_indices)) != len(image_style_indices)
            or len(set(title_style_indices)) != len(title_style_indices)
        ):
            raise PodRepositoryError("POD retry styles must not contain duplicates", 422)
        if set(image_style_indices).intersection(title_style_indices):
            raise PodRepositoryError("a POD style cannot be retried as both image and title", 422)
        now = _now()
        with self._connect() as connection:
            if not self._is_style_grid_batch(connection, batch_id):
                raise PodRepositoryError("batch retry is only available for new POD batches", 409)
            batch = connection.execute(
                """SELECT status, requested_count, generation_layout FROM pod_customization_batches
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?""",
                (batch_id, workspace_id, owner_user_id),
            ).fetchone()
            if batch is None:
                raise PodRepositoryError("POD batch not found", 404)
            if batch["status"] not in {"completed", "partial_failure", "failed", "cancelled", "settlement_pending"}:
                raise PodRepositoryError("POD batch must settle before retrying failed styles", 409)
            requested_count = int(batch["requested_count"])
            if any(not 1 <= index <= requested_count for index in (*image_style_indices, *title_style_indices)):
                raise PodRepositoryError("POD style index is outside the batch range", 422)

            column_layout = str(batch["generation_layout"] or "") == GENERATION_LAYOUT_COLUMN
            column_retry_plan: list[tuple[str, int, tuple[int, ...], tuple[str, ...]]] = []
            if column_layout and image_style_indices:
                retry_group_indices = sorted({style_group_index(index) for index in image_style_indices})
                expanded_styles = {
                    style for group_index in retry_group_indices for style in group_style_indices(group_index)
                }
                if expanded_styles.intersection(title_style_indices):
                    raise PodRepositoryError("a POD style cannot be retried as both image and title", 422)
                for group_index in retry_group_indices:
                    group_row = connection.execute(
                        """SELECT group_id FROM pod_customization_style_groups
                           WHERE batch_id = ? AND group_index = ?""",
                        (batch_id, group_index),
                    ).fetchone()
                    if group_row is None:
                        raise PodRepositoryError("POD column group not found", 404)
                    group_id = str(group_row["group_id"])
                    sheet_rows = connection.execute(
                        """SELECT role, status FROM pod_customization_group_sheets
                           WHERE group_id = ?""",
                        (group_id,),
                    ).fetchall()
                    sheet_statuses = {
                        str(row["role"]): str(row["status"]) for row in sheet_rows
                    }
                    roles = group_roles_to_retry(sheet_statuses)
                    if not roles:
                        raise PodRepositoryError("only styles with unfinished images can be retried", 409)
                    column_retry_plan.append(
                        (group_id, group_index, group_style_indices(group_index), roles)
                    )
            else:
                for style_index in image_style_indices:
                    rows = connection.execute(
                        """SELECT status FROM pod_customization_style_grid_results
                           WHERE batch_id = ? AND style_index = ? ORDER BY variant_index""",
                        (batch_id, style_index),
                    ).fetchall()
                    if len(rows) != 4 or all(row["status"] == "completed" for row in rows):
                        raise PodRepositoryError("only styles with unfinished images can be retried", 409)

            for style_index in title_style_indices:
                title = connection.execute(
                    """SELECT status, style_task_id FROM pod_customization_style_titles
                       WHERE batch_id = ? AND style_index = ?""",
                    (batch_id, style_index),
                ).fetchone()
                ready_images = int(connection.execute(
                    """SELECT COUNT(*) FROM pod_customization_style_grid_results AS results
                       INNER JOIN pod_customization_style_grid_publications AS publications
                         ON publications.result_id = results.result_id
                       WHERE results.batch_id = ? AND results.style_index = ?
                         AND results.status = 'completed' AND publications.public_url <> ''""",
                    (batch_id, style_index),
                ).fetchone()[0])
                if (
                    title is None
                    or title["status"] != "failed"
                    or not title["style_task_id"]
                    or ready_images != 4
                ):
                    raise PodRepositoryError(
                        "only a failed POD title with four public images can be retried", 409
                    )

            next_status = "generating_patterns" if image_style_indices else "generating_titles"
            claimed = connection.execute(
                """UPDATE pod_customization_batches
                   SET status = ?, error_message = '', updated_at = ?, finished_at = '',
                       last_progress_at = ?, execution_epoch = execution_epoch + 1
                   WHERE batch_id = ? AND workspace_id = ? AND owner_user_id = ?
                     AND status IN ('completed', 'partial_failure', 'failed', 'cancelled', 'settlement_pending')""",
                (next_status, now, now, batch_id, workspace_id, owner_user_id),
            )
            if claimed.rowcount != 1:
                raise PodRepositoryError("POD batch must settle before retrying failed styles", 409)
            self._try_record_style_event(
                connection, batch_id, "batch_retry", status=next_status
            )

            if column_retry_plan:
                for group_id, _group_index, group_styles, roles in column_retry_plan:
                    connection.execute(
                        """UPDATE pod_customization_style_groups
                           SET status = ?, current_round = '', updated_at = ?
                           WHERE group_id = ?""",
                        (GROUP_STATUS_QUEUED, now, group_id),
                    )
                    placeholders = ", ".join("?" for _ in group_styles)
                    for role in roles:
                        connection.execute(
                            """UPDATE pod_customization_group_sheets
                               SET status = ?, attempt = 0, error_message = '',
                                   grid_asset_id = '', updated_at = ?
                               WHERE group_id = ? AND role = ?""",
                            (SHEET_STATUS_QUEUED, now, group_id, role),
                        )
                        variant_index = COLUMN_ROLES.index(role) + 1
                        result_rows = connection.execute(
                            f"""SELECT result_id FROM pod_customization_style_grid_results
                                WHERE batch_id = ? AND variant_index = ?
                                  AND style_index IN ({placeholders})""",
                            (batch_id, variant_index, *group_styles),
                        ).fetchall()
                        if len(result_rows) != len(group_styles):
                            raise PodRepositoryError("POD style must keep its four image slots", 409)
                        for result_row in result_rows:
                            connection.execute(
                                """UPDATE pod_customization_style_grid_results
                                   SET status = 'queued', pattern_asset_id = '', composite_asset_id = '',
                                       pattern_fingerprint = '', scene_optimized = 0, error_message = '',
                                       updated_at = ?
                                   WHERE result_id = ?""",
                                (now, result_row["result_id"]),
                            )
                            connection.execute(
                                "DELETE FROM pod_customization_style_grid_publications WHERE result_id = ?",
                                (result_row["result_id"],),
                            )
                    primary_retrying = PRIMARY_ROLE in roles
                    for style_index in group_styles:
                        self._try_record_style_event(
                            connection, batch_id, "style_grid_status",
                            style_index=style_index, status="queued",
                        )
                        if primary_retrying:
                            connection.execute(
                                """UPDATE pod_customization_style_titles
                                   SET style_task_id = '', status = 'queued', title = '', normalized_title = NULL,
                                       visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                                       error_message = '', started_at = '', finished_at = '', updated_at = ?
                                   WHERE batch_id = ? AND style_index = ?""",
                                (now, batch_id, style_index),
                            )
                            connection.execute(
                                "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                                (batch_id, style_index),
                            )
                        else:
                            reset = connection.execute(
                                """UPDATE pod_customization_style_titles
                                   SET status = 'queued', title = '', normalized_title = NULL,
                                       visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                                       error_message = '', started_at = '', finished_at = '', updated_at = ?
                                   WHERE batch_id = ? AND style_index = ? AND status <> 'completed'""",
                                (now, batch_id, style_index),
                            )
                            if reset.rowcount:
                                connection.execute(
                                    "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                                    (batch_id, style_index),
                                )
            else:
                for style_index in image_style_indices:
                    # 一款的四张图来自同一次 2×2 生图调用，重试即整款重生成，
                    # 因此这里连同已完成的槽位一起重置（部分完成的款式也能重试）。
                    updated = connection.execute(
                        """UPDATE pod_customization_style_grid_results
                           SET status = 'generating_pattern', error_message = '', updated_at = ?
                           WHERE batch_id = ? AND style_index = ?""",
                        (now, batch_id, style_index),
                    )
                    if updated.rowcount != 4:
                        raise PodRepositoryError("POD style must keep its four image slots", 409)
                    self._try_record_style_event(
                        connection, batch_id, "style_grid_status",
                        style_index=style_index, status="generating_pattern",
                    )
                    title_reset = connection.execute(
                        """UPDATE pod_customization_style_titles
                           SET style_task_id = '', status = 'queued', title = '', normalized_title = NULL,
                               visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                               error_message = '', started_at = '', finished_at = '', updated_at = ?
                           WHERE batch_id = ? AND style_index = ?""",
                        (now, batch_id, style_index),
                    )
                    if title_reset.rowcount != 1:
                        raise PodRepositoryError("POD style title reset failed", 409)
                    connection.execute(
                        "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                        (batch_id, style_index),
                    )

            for style_index in title_style_indices:
                updated = connection.execute(
                    """UPDATE pod_customization_style_titles
                       SET status = 'generating', title = '', normalized_title = NULL,
                           visual_tags_json = '{}', model = '', prompt_version = '', attempt_count = 0,
                           error_message = '', started_at = ?, finished_at = '', updated_at = ?
                       WHERE batch_id = ? AND style_index = ? AND style_task_id <> ''
                         AND status = 'failed'""",
                    (now, now, batch_id, style_index),
                )
                if updated.rowcount != 1:
                    raise PodRepositoryError(
                        "only a failed POD title with four public images can be retried", 409
                    )
                connection.execute(
                    "DELETE FROM pod_customization_style_copy WHERE batch_id = ? AND style_index = ?",
                    (batch_id, style_index),
                )
            self._refresh_counts(connection, batch_id, now)

    def finish_item_regeneration(
        self,
        batch: dict[str, Any],
        item_id: str,
        *,
        call_id: str,
        grid_cell: int,
        fingerprint: str,
        pattern_asset_id: str,
        composite_asset_id: str,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_batch_items
                   SET status = 'completed', pattern_asset_id = ?, composite_asset_id = ?,
                       pattern_fingerprint = ?, scene_optimized = 0, error_message = '', updated_at = ?
                   WHERE batch_id = ? AND item_id = ? AND status = 'generating_pattern'""",
                (pattern_asset_id, composite_asset_id, fingerprint, now, batch["batch_id"], item_id),
            )
            if result.rowcount != 1:
                raise PodRepositoryError("POD item regeneration is not active", 409)
            connection.execute(
                """INSERT INTO pod_customization_pattern_candidates
                   (candidate_id, batch_id, call_id, workspace_id, owner_user_id, grid_cell, status,
                    rejection_reason, fingerprint, pattern_asset_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'accepted', '', ?, ?, ?)""",
                (uuid.uuid4().hex, batch["batch_id"], call_id, batch["workspace_id"], batch["owner_user_id"],
                 grid_cell, fingerprint, pattern_asset_id, now),
            )
            self._refresh_counts(connection, batch["batch_id"], now)

    def fail_item_regeneration(self, batch_id: str, item_id: str, error_message: str) -> None:
        now = _now()
        with self._connect() as connection:
            item = connection.execute(
                """SELECT pattern_asset_id, composite_asset_id FROM pod_customization_batch_items
                   WHERE batch_id = ? AND item_id = ? AND status = 'generating_pattern'""",
                (batch_id, item_id),
            ).fetchone()
            if item is None:
                raise PodRepositoryError("POD item regeneration is not active", 409)
            restored_status = "completed" if item["pattern_asset_id"] and item["composite_asset_id"] else "failed"
            connection.execute(
                """UPDATE pod_customization_batch_items SET status = ?, error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND item_id = ?""",
                (restored_status, _safe_error(error_message), now, batch_id, item_id),
            )
            self._refresh_counts(connection, batch_id, now)

    def finish_scene_optimization(
        self,
        batch_id: str,
        item_id: str,
        *,
        composite_asset_id: str = "",
        error_message: str = "",
    ) -> None:
        succeeded = bool(composite_asset_id)
        now = _now()
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE pod_customization_style_grid_results
                   SET status = 'completed', composite_asset_id = CASE WHEN ? <> '' THEN ? ELSE composite_asset_id END,
                       scene_optimized = CASE WHEN ? <> '' THEN 1 ELSE scene_optimized END,
                       error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND result_id = ? AND status = 'optimizing_scene'"""
                if self._is_style_grid_batch(connection, batch_id) else
                """UPDATE pod_customization_batch_items
                   SET status = 'completed', composite_asset_id = CASE WHEN ? <> '' THEN ? ELSE composite_asset_id END,
                       scene_optimized = CASE WHEN ? <> '' THEN 1 ELSE scene_optimized END,
                       error_message = ?, updated_at = ?
                   WHERE batch_id = ? AND item_id = ? AND status = 'optimizing_scene'""",
                (composite_asset_id, composite_asset_id, composite_asset_id,
                 "" if succeeded else _safe_error(error_message), now, batch_id, item_id),
            )
            self._refresh_counts(connection, batch_id, now)
        if result.rowcount != 1:
            raise PodRepositoryError("POD scene optimization is not active", 409)

    @staticmethod
    def _decode_title_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        visual_tags = json.loads(result.pop("visual_tags_json") or "{}")
        result["visual_theme"] = str(visual_tags.get("visual_theme") or "")
        result["motif_keywords"] = list(visual_tags.get("motif_keywords") or [])
        result["color_keywords"] = list(visual_tags.get("color_keywords") or [])
        result["listing_ready"] = bool(result.get("listing_ready", 0))
        return result

    @classmethod
    def _insert_direct_title(
        cls,
        connection: sqlite3.Connection,
        trial_id: str,
        title_result: dict[str, Any],
        now: str,
    ) -> None:
        title = str(title_result.get("title") or "").strip()
        normalized = _normalize_title(str(title_result.get("normalized_title") or title)) or None
        visual_tags = {
            "visual_theme": str(title_result.get("visual_theme") or ""),
            "motif_keywords": list(title_result.get("motif_keywords") or ()),
            "color_keywords": list(title_result.get("color_keywords") or ()),
            "visual_signature": str(title_result.get("visual_signature") or ""),
        }
        connection.execute(
            """INSERT INTO pod_customization_direct_listing_titles
               (trial_id, style_task_id, status, title, normalized_title, visual_tags_json,
                model, prompt_version, attempt_count, error_message, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trial_id,
                str(title_result.get("style_task_id") or trial_id),
                str(title_result["status"]),
                title,
                normalized,
                json.dumps(visual_tags),
                str(title_result.get("model") or ""),
                str(title_result.get("prompt_version") or ""),
                max(0, int(title_result.get("attempt_count") or 0)),
                str(title_result.get("error_message") or "")[:500],
                now,
                now,
            ),
        )

    @staticmethod
    def _refresh_counts(
        connection: sqlite3.Connection,
        batch_id: str,
        now: str,
        execution_epoch: int | None = None,
    ) -> None:
        style_grid = connection.execute(
            "SELECT 1 FROM pod_customization_style_grid_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone() is not None
        if style_grid:
            result = connection.execute(
                """WITH style_counts AS (
                       SELECT style_index,
                              SUM(CASE WHEN status IN ('completed', 'failed') THEN 1 ELSE 0 END) AS settled,
                              SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed
                       FROM pod_customization_style_grid_results WHERE batch_id = ? GROUP BY style_index
                   )
                   UPDATE pod_customization_batches
                   SET processed_count = (SELECT COUNT(*) FROM style_counts WHERE settled = 4),
                       completed_count = (SELECT COUNT(*) FROM style_counts WHERE completed = 4),
                       failed_count = (SELECT COUNT(*) FROM style_counts WHERE settled = 4 AND completed < 4),
                       updated_at = ?
                   WHERE batch_id = ?"""
                   + (" AND execution_epoch = ?" if execution_epoch is not None else ""),
                (batch_id, now, batch_id, execution_epoch)
                if execution_epoch is not None else (batch_id, now, batch_id),
            )
            if execution_epoch is not None and result.rowcount != 1:
                # SQLite may report -1 for a CTE-backed UPDATE even when the
                # epoch predicate matched.  Only the follow-up epoch check is
                # authoritative for distinguishing that case from a stale run.
                PodCustomizationRepository._raise_if_execution_expired(
                    connection, batch_id, execution_epoch
                )
            return
        result = connection.execute(
            """UPDATE pod_customization_batches
               SET processed_count = (SELECT COUNT(*) FROM pod_customization_batch_items
                                      WHERE batch_id = ? AND status IN ('completed', 'failed')),
                   completed_count = (SELECT COUNT(*) FROM pod_customization_batch_items
                                      WHERE batch_id = ? AND status = 'completed'),
                   failed_count = (SELECT COUNT(*) FROM pod_customization_batch_items
                                   WHERE batch_id = ? AND status = 'failed'),
                   updated_at = ?
               WHERE batch_id = ?"""
               + (" AND execution_epoch = ?" if execution_epoch is not None else ""),
            (batch_id, batch_id, batch_id, now, batch_id, execution_epoch)
            if execution_epoch is not None
            else (batch_id, batch_id, batch_id, now, batch_id),
        )
        if execution_epoch is not None and result.rowcount != 1:
            PodCustomizationRepository._raise_if_execution_expired(
                connection, batch_id, execution_epoch
            )

    @staticmethod
    def _is_style_grid_batch(connection: sqlite3.Connection, batch_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM pod_customization_style_grid_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone() is not None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_title(value: str) -> str:
    return " ".join(str(value or "").split()).strip().casefold()


def _migration_effect_is_present(connection: sqlite3.Connection, migration_name: str) -> bool:
    return pod_migration_effect_is_present(connection, migration_name)
