"""业务数据同步：导出 → 合并导入 的核心不变量。

与整机迁移的区别：这里逐行合并，只覆盖更旧的行，且 workspace_id 会重映射到
目标机；凭证列与机器相关列不随包走，重复导入保持幂等。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from wh_local import business_sync

SCHEMA = [
    "CREATE TABLE workspaces (workspace_id TEXT PRIMARY KEY, name TEXT, created_at TEXT)",
    "CREATE TABLE order_profit_items ("
    "id TEXT PRIMARY KEY, workspace_id TEXT, order_sn TEXT, amount REAL, updated_at TEXT, "
    "order_time TEXT)",
    "CREATE TABLE order_profit_settings ("
    "workspace_id TEXT PRIMARY KEY, exchange_rate REAL, updated_at TEXT)",
    "CREATE TABLE store_accounts ("
    "id TEXT PRIMARY KEY, workspace_id TEXT, shop_name TEXT, password_enc TEXT, "
    "instance_tag TEXT, updated_at TEXT)",
    "CREATE TABLE store_metrics ("
    "workspace_id TEXT, shop_name TEXT, gmv REAL, updated_at TEXT, captured_at TEXT)",
    "CREATE TABLE order_shop_claims ("
    "workspace_id TEXT, parent_order_sn TEXT, sub_order_sn TEXT, sku_id TEXT, shop_name TEXT, "
    "first_seen_at TEXT, last_seen_at TEXT, "
    "PRIMARY KEY (workspace_id, parent_order_sn, sub_order_sn, sku_id, shop_name))",
    "CREATE TABLE profit_activity_settings ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, save_root TEXT, note TEXT, "
    "updated_at TEXT)",
]


def _make_db(path: Path, workspace: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    for statement in SCHEMA:
        conn.execute(statement)
    conn.execute(
        "INSERT INTO workspaces VALUES (?, ?, ?)", (workspace, "默认空间", "2026-01-01T00:00:00Z")
    )
    conn.commit()
    return conn


def _zip_names(path: Path) -> set[str]:
    with zipfile.ZipFile(path) as archive:
        return set(archive.namelist())


def _rewrite_package(source: Path, target: Path, mutate) -> None:
    """复制包并按 mutate(manifest, members) 改内容，用来构造坏包。"""
    with zipfile.ZipFile(source) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        members = {name: archive.read(name) for name in archive.namelist()}
    mutate(manifest, members)
    members["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)


@pytest.fixture()
def packages(tmp_path: Path):
    src_db = tmp_path / "src" / "workbench.sqlite3"
    dst_db = tmp_path / "dst" / "workbench.sqlite3"
    src = _make_db(src_db, "ws-office")
    dst = _make_db(dst_db, "ws-home")
    try:
        src.executemany(
            "INSERT INTO order_profit_items VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("item-shared", "ws-office", "SN-1", 120.0, "2026-12-01T08:00:00+00:00", "2026-12-01 09:00:00"),
                ("item-only-src", "ws-office", "SN-2", 55.0, "2026-12-01T08:00:00+00:00", "2026-11-20 09:00:00"),
            ],
        )
        src.execute(
            "INSERT INTO order_profit_settings VALUES (?, ?, ?)",
            ("ws-office", 7.1, "2026-12-01T08:00:00+00:00"),
        )
        src.execute(
            "INSERT INTO store_accounts VALUES (?, ?, ?, ?, ?, ?)",
            ("acc-src", "ws-office", "办公店", "DPAPI-CIPHER", "tag-office", "2026-12-01T08:00:00+00:00"),
        )
        src.execute(
            "INSERT INTO store_metrics VALUES (?, ?, ?, ?, ?)",
            ("ws-office", "办公店", 100.0, "2026-12-02T08:00:00+00:00", "2026-12-02 09:00:00"),
        )
        src.execute(
            "INSERT INTO order_shop_claims VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ws-office", "P-1", "S-1", "SKU-1", "办公店", "2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z"),
        )
        src.execute(
            "INSERT INTO profit_activity_settings (workspace_id, save_root, note, updated_at) VALUES (?, ?, ?, ?)",
            ("ws-office", "D:/office", "办公机备注", "2026-12-01T08:00:00+00:00"),
        )
        dst.executemany(
            "INSERT INTO order_profit_items VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("item-shared", "ws-home", "SN-1", 90.0, "2026-11-01T08:00:00+00:00", "2026-12-01 09:00:00"),
                ("item-only-dst", "ws-home", "SN-9", 10.0, "2026-12-01T08:00:00+00:00", "2026-12-01 10:00:00"),
            ],
        )
        dst.execute(
            "INSERT INTO order_profit_settings VALUES (?, ?, ?)",
            ("ws-home", 7.0, "2026-11-01T08:00:00+00:00"),
        )
        dst.execute(
            "INSERT INTO store_accounts VALUES (?, ?, ?, ?, ?, ?)",
            ("acc-src", "ws-home", "家里店", "HOME-CIPHER", "tag-home", "2026-11-01T08:00:00+00:00"),
        )
        dst.execute(
            "INSERT INTO store_metrics VALUES (?, ?, ?, ?, ?)",
            ("ws-home", "办公店", 90.0, "2026-12-01T08:00:00+00:00", "2026-12-01 09:00:00"),
        )
        dst.execute(
            "INSERT INTO order_shop_claims VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ws-home", "P-1", "S-1", "SKU-1", "办公店", "2026-11-20T00:00:00Z", "2026-12-02T00:00:00Z"),
        )
        dst.execute(
            "INSERT INTO profit_activity_settings (workspace_id, save_root, note, updated_at) VALUES (?, ?, ?, ?)",
            ("ws-home", "E:/home", "家里机备注", "2026-11-01T08:00:00+00:00"),
        )
        src.commit()
        dst.commit()
    finally:
        src.close()
        dst.close()

    archive = tmp_path / "office.mainpgsync"
    business_sync.export_package(src_db, archive)
    return archive, src_db, dst_db


def test_plan_lists_business_tables(packages) -> None:
    _archive, _src_db, dst_db = packages
    plan = business_sync.collect_sync_plan(dst_db)
    names = {entry["table"] for entry in plan["tables"]}
    assert "order_profit_items" in names
    assert plan["workspace_id"] == "ws-home"


def test_package_excludes_credentials_and_machine_columns(packages) -> None:
    archive, _src_db, _dst_db = packages
    with zipfile.ZipFile(archive) as payload:
        manifest = json.loads(payload.read("manifest.json"))
        accounts = json.loads(
            payload.read("data/store_accounts.jsonl").decode("utf-8").strip()
        )
        activity = json.loads(
            payload.read("data/profit_activity_settings.jsonl").decode("utf-8").strip()
        )
        for entry in manifest["tables"]:
            data = payload.read(entry["file"])
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
    assert manifest["format"] == business_sync.FORMAT
    assert "password_enc" not in accounts
    assert "instance_tag" not in accounts
    assert "id" not in activity and "save_root" not in activity


def test_merge_keeps_newer_local_and_remaps_workspace(packages) -> None:
    archive, _src_db, dst_db = packages
    result = business_sync.merge_package(archive, dst_db)
    assert result["workspace_id"] == "ws-home"

    conn = sqlite3.connect(str(dst_db))
    try:
        rows = {
            row[0]: row
            for row in conn.execute(
                "SELECT id, workspace_id, amount, updated_at FROM order_profit_items"
            )
        }
        # 源端更新 → 覆盖，workspace 改为本机。
        assert rows["item-shared"][1] == "ws-home"
        assert rows["item-shared"][2] == pytest.approx(120.0)
        # 本机独有行保留；源端独有行补进来。
        assert "item-only-dst" in rows and "item-only-src" in rows
        assert rows["item-only-src"][1] == "ws-home"
        # 设置表按 workspace 命中，汇率更新。
        assert conn.execute(
            "SELECT exchange_rate FROM order_profit_settings WHERE workspace_id='ws-home'"
        ).fetchone()[0] == pytest.approx(7.1)
        # 账号：办公机密码不覆盖本机密码，实例列也不动。
        account = conn.execute(
            "SELECT shop_name, password_enc, instance_tag FROM store_accounts WHERE id='acc-src'"
        ).fetchone()
        assert account[0] == "办公店"
        assert account[1] == "HOME-CIPHER"
        assert account[2] == "tag-home"
        # 无主键表按 (workspace, shop_name) 命中，不产生重复行。
        metrics = conn.execute(
            "SELECT COUNT(1), MAX(gmv) FROM store_metrics WHERE shop_name='办公店'"
        ).fetchone()
        assert metrics[0] == 1
        assert metrics[1] == pytest.approx(100.0)
        # 认领记录：首见取小、末见取大。
        claim = conn.execute(
            "SELECT first_seen_at, last_seen_at FROM order_shop_claims WHERE parent_order_sn='P-1'"
        ).fetchone()
        assert claim[0] == "2026-11-20T00:00:00Z"
        assert claim[1] == "2026-12-03T00:00:00Z"
        # 单行设置：更新备注，不新增第二行、不动本机 save_root。
        settings = conn.execute(
            "SELECT COUNT(1), note, save_root FROM profit_activity_settings"
        ).fetchone()
        assert settings[0] == 1
        assert settings[1] == "办公机备注"
        assert settings[2] == "E:/home"
    finally:
        conn.close()


def test_import_is_idempotent(packages) -> None:
    archive, _src_db, dst_db = packages
    business_sync.merge_package(archive, dst_db)
    again = business_sync.merge_package(archive, dst_db)
    assert again["inserted"] == 0
    assert again["updated"] == 0


def test_older_incoming_does_not_overwrite(packages, tmp_path: Path) -> None:
    archive, _src_db, dst_db = packages
    conn = sqlite3.connect(str(dst_db))
    try:
        conn.execute(
            "UPDATE order_profit_items SET amount = 999, updated_at = '2026-12-20T00:00:00+00:00' "
            "WHERE id = 'item-shared'"
        )
        conn.commit()
    finally:
        conn.close()
    business_sync.merge_package(archive, dst_db)
    conn = sqlite3.connect(str(dst_db))
    try:
        assert conn.execute(
            "SELECT amount FROM order_profit_items WHERE id='item-shared'"
        ).fetchone()[0] == pytest.approx(999.0)
    finally:
        conn.close()


def test_future_timestamp_counts_as_conflict(packages, tmp_path: Path) -> None:
    archive, _src_db, dst_db = packages

    def make_future(manifest, members):
        entry = next(e for e in manifest["tables"] if e["table"] == "order_profit_items")
        data = members[entry["file"]]
        rows = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
        rows[0]["updated_at"] = "2099-01-01T00:00:00+00:00"
        payload = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
        members[entry["file"]] = payload.encode("utf-8")
        entry["sha256"] = hashlib.sha256(members[entry["file"]]).hexdigest()

    tempered = tmp_path / "future.mainpgsync"
    _rewrite_package(archive, tempered, make_future)
    result = business_sync.merge_package(tempered, dst_db)
    assert result["conflict"] >= 1


def test_rejects_broken_packages(packages, tmp_path: Path) -> None:
    archive, _src_db, dst_db = packages

    def bad_format(manifest, members):
        manifest["format"] = "something-else"

    wrong = tmp_path / "wrong.mainpgsync"
    _rewrite_package(archive, wrong, bad_format)
    with pytest.raises(business_sync.SyncError):
        business_sync.merge_package(wrong, dst_db)

    def bad_schema(manifest, members):
        manifest["schema_version"] = 99

    newer = tmp_path / "newer.mainpgsync"
    _rewrite_package(archive, newer, bad_schema)
    with pytest.raises(business_sync.SyncError):
        business_sync.merge_package(newer, dst_db)

    def corrupt(manifest, members):
        entry = next(e for e in manifest["tables"] if e["table"] == "order_profit_items")
        members[entry["file"]] = b'{"id": "tampered"}\n'

    broken = tmp_path / "broken.mainpgsync"
    _rewrite_package(archive, broken, corrupt)
    with pytest.raises(business_sync.SyncError):
        business_sync.merge_package(broken, dst_db)

    plain = tmp_path / "plain.mainpgsync"
    plain.write_bytes(b"not a zip")
    with pytest.raises(business_sync.SyncError):
        business_sync.merge_package(plain, dst_db)


def test_zip_slip_entries_are_ignored(packages, tmp_path: Path) -> None:
    archive, _src_db, dst_db = packages

    def add_evil(manifest, members):
        members["data/../../evil.jsonl"] = b'{"id": "x"}\n'
        manifest["tables"].append(
            {
                "table": "order_profit_items",
                "file": "data/../../evil.jsonl",
                "columns": ["id"],
                "key_columns": ["id"],
                "time_column": "updated_at",
                "mode": "lww",
                "rows": 1,
                "sha256": hashlib.sha256(b'{"id": "x"}\n').hexdigest(),
            }
        )

    evil = tmp_path / "evil.mainpgsync"
    _rewrite_package(archive, evil, add_evil)
    result = business_sync.merge_package(evil, dst_db)
    assert all(item.get("table") != "evil" for item in result["tables"])
    assert not (tmp_path / "evil.jsonl").exists()


def test_export_filters_by_date_range(packages, tmp_path: Path) -> None:
    _archive, src_db, _dst_db = packages
    ranged = tmp_path / "ranged.mainpgsync"
    business_sync.export_package(
        src_db, ranged, date_from="2026-12-01", date_to="2026-12-01"
    )
    with zipfile.ZipFile(ranged) as payload:
        manifest = json.loads(payload.read("manifest.json"))
        items = [
            json.loads(line)
            for line in payload.read("data/order_profit_items.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]
        settings = [
            json.loads(line)
            for line in payload.read("data/order_profit_settings.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]
        claims = [
            json.loads(line)
            for line in payload.read("data/order_shop_claims.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]

    assert manifest["date_from"] == "2026-12-01"
    assert manifest["date_to"] == "2026-12-01"
    # 订单按下单日期过滤：11-20 的那条不进包。
    assert [row["id"] for row in items] == ["item-shared"]
    # 配置表始终完整导出，否则合并后汇率/账号会缺失。
    assert len(settings) == 1
    # 认领记录按 last_seen_at 过滤：12-03 不在 12-01 范围内。
    assert claims == []

    plan = business_sync.collect_sync_plan(src_db, "2026-12-01", "2026-12-01")
    item_entry = next(item for item in plan["tables"] if item["table"] == "order_profit_items")
    assert item_entry["rows"] == 1
    assert item_entry["filtered"] is True
    assert plan["date_from"] == "2026-12-01"


def test_rejects_invalid_date_range(packages) -> None:
    _archive, _src_db, dst_db = packages
    with pytest.raises(business_sync.SyncError):
        business_sync.collect_sync_plan(dst_db, "2026-13-01", "2026-12-02")
    with pytest.raises(business_sync.SyncError):
        business_sync.collect_sync_plan(dst_db, "2026-12-05", "2026-12-01")
    with pytest.raises(business_sync.SyncError):
        business_sync.collect_sync_plan(dst_db, "2026-12-01", None)
