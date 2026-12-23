"""修复账号隔离迁移遗留的「记录已换工作区、文件仍留在 default 目录」错配。

背景（2026-12-04 定位）：``core:customer_workspace_isolation_v1`` 迁移把业务表的
``workspace_id`` 从 ``default`` 整体改到 ``acct_<账号>``，但磁盘上的素材目录名是按
``sha256(workspace_id)[:24]`` 算的，迁移只改了数据库、没有搬目录。于是记录的
``managed_path`` 仍指向 ``workspaces/37a8eec…``（default 的哈希），而按当前
``workspace_id`` 期望的目录是 ``workspaces/<新哈希>``，后端做「路径必须在工作区根下」
校验时找不到文件，返回 404。

本模块只做两件事，都可重复执行（幂等）：
1. 把文件从旧工作区目录原子搬到新工作区目录（同一数据根内 ``os.replace``）；
2. 把这些行的路径列回填成新路径。

不删任何数据；搬不动的行保持原样，下次启动/下次运行重试。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("wh_local.workspace_asset_repair")

#: 与 infrastructure/assets.py 的目录约定保持一致。
#: 素材根 = <data_dir>/product-processing-assets，工作区目录在
#: <素材根>/outputs/<子目录>/workspaces/<workspace_key>/ 下。
ASSET_ROOT_NAME = "product-processing-assets"

#: (表名, 路径列, outputs 下的子目录)
WORKSPACE_ASSET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("product_processing_preview_image_assets", "managed_path", "preview-assets"),
    ("product_processing_media_assets", "managed_path", "media-assets"),
    ("product_processing_dimension_assets", "managed_path", "dimension-canvas"),
    ("product_processing_combo_sources", "local_path", "combo-sources"),
)

#: 匹配形如 ``...\\workspaces\\<key>\\<tail>`` 的路径，key 即工作区哈希。
_WORKSPACE_PATH_RE = re.compile(
    r"^(?P<head>.*[\\/]workspaces[\\/])(?P<key>[^\\/]+)(?P<tail>[\\/].*)$",
    re.IGNORECASE,
)


def workspace_key(workspace_id: str) -> str:
    """工作区目录哈希：``sha256(workspace_id)[:24]``（与 assets.py 完全一致）。"""
    return hashlib.sha256(str(workspace_id or "").encode("utf-8")).hexdigest()[:24]


@dataclass
class RepairStats:
    scanned: int = 0
    ok: int = 0  # 路径哈希已与 workspace_id 一致，无需处理
    pending: int = 0  # 需要搬移、旧位置有文件
    at_target: int = 0  # 旧位置没了但新位置已有文件，只需回填路径
    missing: int = 0  # 新旧位置都没有文件
    failed: int = 0  # 搬移/回填异常
    non_workspace: int = 0  # 路径不含 workspaces/<key>，不属于工作区素材
    shared: int = 0  # 同一物理文件被多个工作区引用（用复制而非搬移）
    moved: int = 0  # 实际搬移文件数（dry-run 时为 0）
    copied: int = 0  # 实际复制文件数（多工作区共享，dry-run 时为 0）
    recoverable: int = 0  # 目标文件不见了、但素材根里能找到同内容文件（dry-run 统计）
    recovered: int = 0  # 实际从素材根其他位置找回的行数（dry-run 时为 0）
    updated: int = 0  # 实际回填路径的行数（dry-run 时为 0）
    failures: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def summary(self) -> str:
        return (
            f"scanned={self.scanned} ok={self.ok} pending={self.pending} "
            f"at_target={self.at_target} missing={self.missing} failed={self.failed} "
            f"non_workspace={self.non_workspace} shared={self.shared} "
            f"recoverable={self.recoverable} recovered={self.recovered} "
            f"moved={self.moved} copied={self.copied} updated={self.updated}"
        )


def _norm(path: str) -> str:
    return os.path.normcase(str(path)).replace("/", "\\")


def _within(root: Path, candidate: Path) -> bool:
    """candidate 是否在 root 之内（大小写不敏感，Windows 友好）。"""
    root_s = _norm(root)
    cand_s = _norm(candidate)
    return cand_s == root_s or cand_s.startswith(root_s.rstrip("\\") + "\\")


def _build_name_index(asset_root: Path) -> dict[str, list[Path]]:
    """素材根下「文件名 -> 路径」索引，用于按内容哈希找回丢失的文件。"""
    index: dict[str, list[Path]] = {}
    for dirpath, _dirnames, filenames in os.walk(asset_root):
        for name in filenames:
            index.setdefault(name.lower(), []).append(Path(dirpath) / name)
    return index


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_same_content(index: dict[str, list[Path]], dst: Path) -> Path | None:
    """按目标文件名找同内容文件；文件名为 sha256 时逐个校验内容。"""
    candidates = index.get(dst.name.lower()) or []
    stem = dst.stem.lower()
    verify = len(stem) == 64 and all(c in "0123456789abcdef" for c in stem)
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            if verify and _sha256_file(candidate) != stem:
                continue
            return candidate
        except OSError:
            continue
    return None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.DatabaseError:
        return None
    if not rows:
        return None
    return {str(row[1]) for row in rows}


def relocate_workspace_assets(
    conn: sqlite3.Connection,
    database_path: Path,
    *,
    data_dir: Path | None = None,
    dry_run: bool = False,
    backup: bool = True,
) -> RepairStats:
    """把错位的工作区素材文件搬到正确目录并回填路径。

    ``dry_run=True`` 时只统计不落盘；返回的 ``RepairStats`` 里 ``pending`` 即
    「可搬移数」、``missing`` 即「文件确实不在的数」。
    """
    stats = RepairStats(started_at=datetime.now().isoformat(timespec="seconds"))
    data_dir = Path(data_dir) if data_dir is not None else Path(database_path).parent
    asset_root = (data_dir / ASSET_ROOT_NAME).resolve()
    if not asset_root.is_dir():
        stats.finished_at = datetime.now().isoformat(timespec="seconds")
        return stats

    if not dry_run and backup:
        _backup_database(conn, Path(database_path))

    # 第一遍（跨表）：算好每行的目标路径，并统计同一物理文件被多少种工作区引用。
    # 若被多个工作区引用（预览图/媒体表可能共用同一源文件），必须复制而不是搬移，
    # 否则会把另一侧弄坏。
    plans: list[tuple[str, str, sqlite3.Row, Path]] = []
    targets_by_src: dict[str, set[str]] = {}
    for table, column, _sub in WORKSPACE_ASSET_SPECS:
        columns = _table_columns(conn, table)
        if not columns or column not in columns or "workspace_id" not in columns:
            continue
        try:
            rows = conn.execute(
                f'SELECT id, workspace_id, "{column}" AS p FROM "{table}" '
                f'WHERE "{column}" IS NOT NULL AND "{column}" <> \'\''
            ).fetchall()
        except sqlite3.DatabaseError as exc:  # 表结构异常时跳过，不阻塞启动
            logger.warning("skip %s: %s", table, exc)
            continue

        for row in rows:
            stats.scanned += 1
            raw = str(row["p"] or "")
            match = _WORKSPACE_PATH_RE.match(raw)
            if not match:
                stats.non_workspace += 1
                continue
            old_key = match.group("key")
            new_key = workspace_key(str(row["workspace_id"] or ""))
            if old_key.lower() == new_key.lower():
                path = Path(os.path.abspath(raw))
                if path.is_file():
                    stats.ok += 1
                    continue
                # 路径前缀已对、但文件本身不见了：也尝试按内容找回。
                if _within(asset_root, path):
                    plans.append((table, column, row, path))
                else:
                    stats.non_workspace += 1
                continue

            src = Path(os.path.abspath(raw))
            dst = Path(os.path.abspath(match.group("head") + new_key + match.group("tail")))
            # 只允许在素材根内搬移，防御脏数据把文件挪到别处。
            if not (_within(asset_root, src) and _within(asset_root, dst)):
                stats.non_workspace += 1
                continue
            plans.append((table, column, row, dst))
            targets_by_src.setdefault(_norm(str(src)), set()).add(new_key.lower())

    # 第二遍：搬移/复制文件并回填路径。
    name_index: dict[str, list[Path]] | None = None
    for table, column, row, dst in plans:
        src = Path(os.path.abspath(str(row["p"] or "")))
        shared = len(targets_by_src.get(_norm(str(src)), ())) > 1
        if src.is_file() and _norm(str(src)) != _norm(str(dst)):
            stats.pending += 1
            if shared:
                stats.shared += 1
            if dry_run:
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if shared:
                    shutil.copy2(src, dst)
                    stats.copied += 1
                else:
                    os.replace(src, dst)
                    stats.moved += 1
            except OSError as exc:
                stats.failed += 1
                stats.failures.append(f"{table}#{row['id']}: {exc}")
                continue
        elif dst.is_file():
            # 之前已搬过文件、但数据库路径没来得及回填：只补路径。
            stats.at_target += 1
            if dry_run:
                continue
        else:
            # 旧位置和新位置都没有：素材根里可能还留着同内容文件（文件名即
            # sha256），校验内容后复制到目标位置，避免永久 404。
            if name_index is None:
                name_index = _build_name_index(asset_root)
            replacement = _find_same_content(name_index, dst)
            if replacement is None:
                stats.missing += 1
                continue
            stats.recoverable += 1
            if dry_run:
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(replacement, dst)
                stats.recovered += 1
            except OSError as exc:
                stats.failed += 1
                stats.failures.append(f"{table}#{row['id']} recover: {exc}")
                continue

        if dry_run:
            continue
        try:
            conn.execute(
                f'UPDATE "{table}" SET "{column}" = ? WHERE id = ?',
                (str(dst), row["id"]),
            )
            stats.updated += 1
        except sqlite3.DatabaseError as exc:
            stats.failed += 1
            stats.failures.append(f"{table}#{row['id']} update: {exc}")

    if not dry_run:
        conn.commit()
    stats.finished_at = datetime.now().isoformat(timespec="seconds")
    return stats


def _backup_database(conn: sqlite3.Connection, database_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = database_path.with_name(f"{database_path.name}.pre-asset-relocation-{stamp}.bak")
    if target.exists():
        target = database_path.with_name(
            f"{database_path.name}.pre-asset-relocation-{stamp}-{os.getpid()}.bak"
        )
    dest = sqlite3.connect(str(target))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    logger.info("database backed up before relocation: %s", target)
    return target


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="修复账号隔离迁移遗留的素材路径错配")
    parser.add_argument("--db", required=True, help="workbench.sqlite3 路径")
    parser.add_argument(
        "--data-dir",
        default="",
        help="数据目录（默认取 db 所在目录；素材根=该目录下的 product-processing-assets）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际执行搬移与回填；不加则只做只读 dry-run",
    )
    parser.add_argument("--no-backup", action="store_true", help="apply 时跳过数据库备份")
    args = parser.parse_args(argv)

    database_path = Path(args.db)
    data_dir = Path(args.data_dir) if args.data_dir else database_path.parent
    conn = sqlite3.connect(str(database_path))
    conn.row_factory = sqlite3.Row
    try:
        stats = relocate_workspace_assets(
            conn,
            database_path,
            data_dir=data_dir,
            dry_run=not args.apply,
            backup=not args.no_backup,
        )
    finally:
        conn.close()

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] {stats.summary()}")
    for line in stats.failures[:20]:
        print(f"  ! {line}")
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":  # pragma: no cover - 手工运维入口
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(_main())
