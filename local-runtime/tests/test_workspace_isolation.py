from wh_local.customer.contracts import CustomerAuthResult
from wh_local.customer.db_store import SQLiteCustomerSessionStore
from wh_local.customer.local_session import LocalSessionService
from wh_local.db import connect, init_db


def _add_account(conn, user_id: str, username: str, created_at: str, workspace_id: str = "default") -> None:
    conn.execute(
        """
        INSERT INTO customer_users (
            user_id, remote_customer_id, username, email, role, workspace_id, created_at, updated_at
        )
        VALUES (?, '', ?, ?, 'admin', ?, ?, ?)
        """,
        (user_id, username, f"{username}@example.com", workspace_id, created_at, created_at),
    )


def test_migration_gives_each_account_its_own_workspace(tmp_path) -> None:
    """所有账号曾共用 default；迁移后每个账号独立，历史数据归最早注册的账号。"""
    database = tmp_path / "workbench.sqlite3"
    init_db(database)
    with connect(database) as conn:
        _add_account(conn, "cust_old", "20223823", "2026-09-24T00:00:00+00:00")
        _add_account(conn, "cust_new", "717", "2026-12-03T00:00:00+00:00")
        conn.execute(
            "INSERT INTO product_processing_drafts (workspace_id, product_name, created_at, updated_at) "
            "VALUES ('default', 'legacy-draft', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO product_processing_tasks (workspace_id, status, created_at, updated_at) "
            "VALUES ('default', 'queued', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')"
        )
        conn.commit()

    init_db(database)

    with connect(database) as conn:
        workspaces = {
            row["user_id"]: row["workspace_id"]
            for row in conn.execute("SELECT user_id, workspace_id FROM customer_users")
        }
        assert workspaces == {"cust_old": "acct_cust_old", "cust_new": "acct_cust_new"}
        assert conn.execute(
            "SELECT workspace_id FROM product_processing_drafts"
        ).fetchone()["workspace_id"] == "acct_cust_old"
        assert conn.execute(
            "SELECT workspace_id FROM product_processing_tasks"
        ).fetchone()["workspace_id"] == "acct_cust_old"
        for workspace_id in ("acct_cust_old", "acct_cust_new"):
            assert conn.execute(
                "SELECT 1 FROM workspaces WHERE workspace_id = ?", (workspace_id,)
            ).fetchone() is not None
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = 'core:customer_workspace_isolation_v1'"
        ).fetchone() is not None

    # 再跑一次应完全幂等，不会把已归属的数据改回去。
    init_db(database)
    with connect(database) as conn:
        assert conn.execute(
            "SELECT workspace_id FROM product_processing_drafts"
        ).fetchone()["workspace_id"] == "acct_cust_old"


def test_login_assigns_distinct_workspaces_per_account(tmp_path) -> None:
    """同一台电脑上两个账号登录后拿到不同工作区，会话也按各自工作区保存。"""
    database = tmp_path / "workbench.sqlite3"
    init_db(database)
    sessions = LocalSessionService(SQLiteCustomerSessionStore(database))

    first = sessions.login_customer(CustomerAuthResult(customer_id="cust_a", username="a"))
    second = sessions.login_customer(CustomerAuthResult(customer_id="cust_b", username="b"))

    assert first.workspace_id == "acct_cust_a"
    assert second.workspace_id == "acct_cust_b"
    assert first.workspace_id != second.workspace_id
    store = sessions.store
    assert store.get_session(first.token).workspace_id == "acct_cust_a"  # type: ignore[union-attr]
    assert store.get_session(second.token).workspace_id == "acct_cust_b"  # type: ignore[union-attr]
