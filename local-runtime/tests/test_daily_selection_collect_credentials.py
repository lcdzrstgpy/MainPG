from types import SimpleNamespace
from pathlib import Path

import pytest
from fastapi import HTTPException

from wh_local.app import main as app_main


def _actor() -> "app_main.DailySelectionActor":
    from wh_local.data_collection import DailySelectionActor

    return DailySelectionActor(actor_id="account-1", workspace_id="default")


def test_provider_config_falls_back_to_bundled_onebound_credentials(monkeypatch) -> None:
    """服务器下发失败时回落到安装包内置 onebound.enc 凭据（下载即可用）。"""
    config = SimpleNamespace(
        customer_auth_base_url="https://auth.example.test",
        onebound_1688_api_key="bundled-key",
        onebound_1688_api_secret="bundled-secret",
        onebound_1688_base_url="https://api-gw.onebound.cn/1688",
        onebound_1688_enabled=True,
    )

    def _unreachable(**_kwargs):
        raise app_main.CollectCredentialsError("cannot reach collect-key service: SSL EOF")

    monkeypatch.setattr(app_main, "default_config", lambda: config)
    monkeypatch.setattr(app_main, "request_collect_credentials", _unreachable)

    resolved = app_main._provider_config(_actor())
    assert resolved["api_key"] == "bundled-key"
    assert resolved["api_secret"] == "bundled-secret"
    assert resolved["base_url"] == "https://api-gw.onebound.cn/1688"
    assert resolved["enabled"] is True


def test_provider_config_prefers_server_credentials_over_bundled(monkeypatch) -> None:
    """服务器下发成功时优先用服务器凭据，而不是内置兜底。"""
    config = SimpleNamespace(
        customer_auth_base_url="https://auth.example.test",
        onebound_1688_api_key="bundled-key",
        onebound_1688_api_secret="bundled-secret",
        onebound_1688_base_url="https://api-gw.onebound.cn/1688",
        onebound_1688_enabled=True,
    )

    def _granted(**_kwargs):
        return {"api_key": "server-key", "api_secret": "server-secret", "base_url": "https://api-gw.onebound.cn/1688"}

    monkeypatch.setattr(app_main, "default_config", lambda: config)
    monkeypatch.setattr(app_main, "request_collect_credentials", _granted)

    resolved = app_main._provider_config(_actor())
    assert resolved["api_key"] == "server-key"
    assert resolved["api_secret"] == "server-secret"


def test_provider_config_fails_closed_without_any_credentials(monkeypatch) -> None:
    """服务器失败且无内置凭据时，仍然 403 失败关闭（不泄露任何 key）。"""
    config = SimpleNamespace(
        customer_auth_base_url="https://auth.example.test",
        onebound_1688_api_key="",
        onebound_1688_api_secret="",
        onebound_1688_base_url="https://api-gw.onebound.cn/1688",
        onebound_1688_enabled=True,
    )

    def _unreachable(**_kwargs):
        raise app_main.CollectCredentialsError("cannot reach collect-key service: SSL EOF")

    monkeypatch.setattr(app_main, "default_config", lambda: config)
    monkeypatch.setattr(app_main, "request_collect_credentials", _unreachable)

    with pytest.raises(HTTPException) as caught:
        app_main._provider_config(_actor())

    assert caught.value.status_code == 403
    assert "cannot reach collect-key service" in str(caught.value.detail)