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
    "CREATE TABLE product_processing_media_assets ("
    "id TEXT PRIMARY KEY, workspace_id TEXT, managed_path TEXT, byte_size INTEGER, "
    "created_at TEXT, updated_at TEXT)",
    "CREATE TABLE product_processing_tasks ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, status TEXT, "
    "created_at TEXT, updated_at TEXT)",
    "CREATE TABLE product_processing_task_items ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, product_draft_id INTEGER, "
    "created_at TEXT, updated_at TEXT)",
    "CREATE TABLE product_processing_drafts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, product_name TEXT, "
    "handoff_id TEXT, handoff_idempotency_key TEXT, image_path TEXT, "
    "created_at TEXT, updated_at TEXT)",
    "CREATE TABLE product_processing_source_images ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, product_draft_id INTEGER, task_id INTEGER, "
    "url TEXT, local_path TEXT, created_at TEXT)",
    "CREATE TABLE product_processing_media_bindings ("
    "id TEXT PRIMARY KEY, workspace_id TEXT, asset_id TEXT, product_draft_id INTEGER, "
    "task_id INTEGER, task_item_id INTEGER, created_at TEXT, updated_at TEXT)",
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
        rows = list(
            conn.execute(
                "SELECT id, workspace_id, amount, updated_at FROM order_profit_items"
            )
        )
        by_id = {row[0]: row for row in rows}
        # 跨账号导入是复制：本机原有行保持不动，源端行以新主键补进来。
        assert by_id["item-shared"][1] == "ws-home"
        assert by_id["item-shared"][2] == pytest.approx(90.0)
        copied = [row for row in rows if row[1] == "ws-home" and row[2] > 100]
        assert len(copied) == 1 and copied[0][0] != "item-shared"
        assert "item-only-src" not in by_id
        assert any(row[1] == "ws-home" for row in rows if row[2] == 55.0)
        # 设置表按 workspace 命中，汇率更新。
        assert conn.execute(
            "SELECT exchange_rate FROM order_profit_settings WHERE workspace_id='ws-home'"
        ).fetchone()[0] == pytest.approx(7.1)
        # 账号复制一份：办公机密码等凭证列不随包走，本机原账号不受影响。
        copied_account = conn.execute(
            "SELECT password_enc, instance_tag, workspace_id FROM store_accounts "
            "WHERE shop_name='办公店'"
        ).fetchone()
        assert copied_account is not None
        assert not copied_account[0] and not copied_account[1]
        assert copied_account[2] == "ws-home"
        home_account = conn.execute(
            "SELECT shop_name, password_enc FROM store_accounts WHERE id='acc-src'"
        ).fetchone()
        assert home_account[0] == "家里店" and home_account[1] == "HOME-CIPHER"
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


def test_collected_product_assets_travel_with_package(packages, tmp_path: Path) -> None:
    _archive, src_db, dst_db = packages
    src_asset = src_db.parent / "product-processing-assets" / "output" / "a.jpg"
    src_asset.parent.mkdir(parents=True, exist_ok=True)
    src_asset.write_bytes(b"fake-jpeg-bytes")

    src = sqlite3.connect(str(src_db))
    src.execute(
        "INSERT INTO product_processing_media_assets VALUES (?, ?, ?, ?, ?, ?)",
        (
            "asset-1",
            "ws-office",
            str(src_asset),
            len(b"fake-jpeg-bytes"),
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
        ),
    )
    src.commit()
    src.close()

    plan = business_sync.collect_sync_plan(src_db)
    assert plan["asset_files"] == 1

    package = tmp_path / "with-assets.mainpgsync"
    exported = business_sync.export_package(src_db, package)
    assert exported["asset_files"] == 1
    assert "assets/output/a.jpg" in _zip_names(package)

    merged = business_sync.merge_package(package, dst_db)
    assert merged["asset_files"] == 1
    dst_asset = dst_db.parent / "product-processing-assets" / "output" / "a.jpg"
    assert dst_asset.read_bytes() == b"fake-jpeg-bytes"
    with sqlite3.connect(str(dst_db)) as conn:
        managed = conn.execute(
            "SELECT managed_path FROM product_processing_media_assets WHERE workspace_id = 'ws-home'"
        ).fetchone()
    assert managed and managed[0] == str(dst_asset)


def test_plan_and_export_only_include_current_account(packages, tmp_path: Path) -> None:
    """同机多账号时，导出只能带当前账号工作区的数据，不能串到别人。"""
    _archive, src_db, _dst_db = packages
    src = sqlite3.connect(str(src_db))
    src.execute(
        "INSERT INTO order_profit_items VALUES (?, ?, ?, ?, ?, ?)",
        (
            "item-other-account",
            "ws-other",
            "SN-9",
            9.0,
            "2026-12-02T08:00:00+00:00",
            "2026-12-02 09:00:00",
        ),
    )
    src.commit()
    src.close()

    plan = business_sync.collect_sync_plan(src_db, workspace_id="ws-other")
    rows = {item["table"]: item["rows"] for item in plan["tables"]}
    assert rows["order_profit_items"] == 1
    assert plan["workspace_id"] == "ws-other"

    scoped = tmp_path / "scoped.mainpgsync"
    business_sync.export_package(src_db, scoped, workspace_id="ws-office")
    with zipfile.ZipFile(scoped) as payload:
        items = [
            json.loads(line)
            for line in payload.read("data/order_profit_items.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]
    assert {row["id"] for row in items} == {"item-shared", "item-only-src"}
    assert all(row["workspace_id"] == "ws-office" for row in items)


def test_import_remaps_rows_to_target_account(packages, tmp_path: Path) -> None:
    """在另一台电脑用另一个账号导入时，所有行归到导入账号的工作区。"""
    archive, _src_db, dst_db = packages
    result = business_sync.merge_package(archive, dst_db, target_workspace_id="acct_home")
    assert result["workspace_id"] == "acct_home"
    with sqlite3.connect(str(dst_db)) as conn:
        copied = list(
            conn.execute(
                "SELECT id, workspace_id, amount FROM order_profit_items "
                "WHERE workspace_id = 'acct_home'"
            )
        )
        original = conn.execute(
            "SELECT workspace_id FROM order_profit_items WHERE id = 'item-shared'"
        ).fetchone()
        settings = {
            row[0] for row in conn.execute("SELECT workspace_id FROM order_profit_settings")
        }
    # 复制到新账号：两行都进来了，但主键重新生成，旧账号原行不动。
    assert len(copied) == 2
    assert all(row[1] == "acct_home" for row in copied)
    assert {row[0] for row in copied}.isdisjoint({"item-shared", "item-only-src"})
    assert {round(row[2]) for row in copied} == {120, 55}
    assert original[0] == "ws-home"
    assert "acct_home" in settings


def test_same_db_cross_account_import_copies_collected_products(tmp_path: Path) -> None:
    """同一台电脑把旧账号数据导入新账号：复制一份并换新主键，旧账号保留。"""
    db = tmp_path / "same" / "workbench.sqlite3"
    conn = _make_db(db, "ws-old")
    conn.execute(
        "INSERT INTO product_processing_media_assets VALUES "
        "('asset-1', 'ws-old', '', 100, '2026-11-01', '2026-11-01')"
    )
    conn.execute(
        "INSERT INTO product_processing_tasks VALUES "
        "(1, 'ws-old', 'done', '2026-11-01', '2026-11-01')"
    )
    conn.execute(
        "INSERT INTO product_processing_drafts VALUES "
        "(1, 'ws-old', '商品A', 'h-1', 'hk-1', '', '2026-11-01', '2026-11-01')"
    )
    conn.execute(
        "INSERT INTO product_processing_task_items VALUES "
        "(1, 1, 1, '2026-11-01', '2026-11-01')"
    )
    conn.execute(
        "INSERT INTO product_processing_source_images VALUES "
        "(1, 1, 1, 'https://img/1.jpg', '', '2026-11-01')"
    )
    conn.execute(
        "INSERT INTO product_processing_media_bindings VALUES "
        "('b-1', 'ws-old', 'asset-1', 1, 1, 1, '2026-11-01', '2026-11-01')"
    )
    conn.commit()
    conn.close()

    package = tmp_path / "collected.mainpgsync"
    business_sync.export_package(db, package, workspace_id="ws-old")
    result = business_sync.merge_package(package, db, target_workspace_id="acct-new")
    assert result["inserted"] > 0

    with sqlite3.connect(str(db)) as local:
        local.row_factory = sqlite3.Row
        drafts = list(local.execute("SELECT id, workspace_id, handoff_id FROM product_processing_drafts"))
        old = [row for row in drafts if row["workspace_id"] == "ws-old"]
        new = [row for row in drafts if row["workspace_id"] == "acct-new"]
        assert len(old) == 1 and len(new) == 1
        new_draft_id = new[0]["id"]
        assert new_draft_id != old[0]["id"]
        assert new[0]["handoff_id"] != "h-1"

        item = local.execute(
            "SELECT task_id, product_draft_id FROM product_processing_task_items "
            "WHERE product_draft_id = ?",
            (new_draft_id,),
        ).fetchone()
        assert item is not None and item["task_id"] != 1
        source = local.execute(
            "SELECT product_draft_id, task_id FROM product_processing_source_images "
            "WHERE product_draft_id = ?",
            (new_draft_id,),
        ).fetchone()
        assert source is not None and source["task_id"] == item["task_id"]
        binding = local.execute(
            "SELECT asset_id, product_draft_id, task_id FROM product_processing_media_bindings "
            "WHERE workspace_id = 'acct-new'"
        ).fetchone()
        assert binding is not None
        assert binding["asset_id"] != "asset-1"
        assert binding["product_draft_id"] == new_draft_id
        assert binding["task_id"] == item["task_id"]
        assets = local.execute(
            "SELECT COUNT(1) FROM product_processing_media_assets"
        ).fetchone()[0]
        assert assets == 2

        counts_before = {
            table: local.execute(f'SELECT COUNT(1) FROM "{table}"').fetchone()[0]
            for table in (
                "product_processing_drafts",
                "product_processing_tasks",
                "product_processing_task_items",
                "product_processing_source_images",
                "product_processing_media_assets",
                "product_processing_media_bindings",
            )
        }
    # 同一个包再导入一次：复用固定的新 id，不产生重复行。
    business_sync.merge_package(package, db, target_workspace_id="acct-new")
    with sqlite3.connect(str(db)) as local:
        counts_after = {
            table: local.execute(f'SELECT COUNT(1) FROM "{table}"').fetchone()[0]
            for table in counts_before
        }
    assert counts_after == counts_before
