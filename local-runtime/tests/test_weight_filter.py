from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from wh_local.data_collection.plugin_queue import DataCollectionPluginQueue
from wh_local.data_collection.shop_repository import ShopCollectionRepository
from wh_local.data_collection.shop_worker import ShopCollectionWorker
from wh_local.db import init_db
from wh_local.modules.basic_settings.router import create_router
from wh_local.modules.product_processing.infrastructure.assets import ProductProcessingAssets
from wh_local.modules.product_processing.infrastructure.database import create_database
from wh_local.modules.product_processing.infrastructure.repository import ProductProcessingRepository
from wh_local.modules.product_processing.service import ProductProcessingService
from wh_local.session import Actor, actor_from_authorization
from wh_local.weight_filter import (
    active_weight_limit,
    format_weight_grams,
    parse_weight_grams,
    payload_weight_grams,
    payload_weight_label,
    read_weight_filter,
    save_weight_filter,
    weight_limit_message,
    weight_limit_violation,
)


def test_parse_format_and_label_helpers() -> None:
    assert parse_weight_grams("350g") == 350
    assert parse_weight_grams("1.2kg") == 1200
    assert parse_weight_grams("500克") == 500
    assert parse_weight_grams("1.2公斤") == 1200
    assert parse_weight_grams("重量: 350g") == 350
    # 无单位数值沿用采集链路约定：小于 2 视为千克，其余按克。
    assert parse_weight_grams("0.5") == 500
    assert parse_weight_grams("350") == 350
    assert parse_weight_grams("") is None
    assert parse_weight_grams("未知") is None
    assert parse_weight_grams(0) is None

    assert format_weight_grams(350) == "350g"
    assert format_weight_grams(1200) == "1.2kg"

    assert payload_weight_label({"weight_text": "重量 350g"}) == "350g"
    assert payload_weight_label({"title": "没有重量信息"}) is None
    assert payload_weight_label({"weight_text": "", "source_attributes": {"颜色": "白色"}}) is None
    assert payload_weight_label({"source_attributes": {"重量": "350g"}}) == "350g"
    assert payload_weight_label({"shipping_package_records": [{"weight_g": 800}]}) == "800g"
    assert (
        payload_weight_label(
            {
                "weight_text": "0.5kg",
                "source_variant_records": [{"weight_kg": 1.2}],
            }
        )
        == "500g~1.2kg"
    )
    assert payload_weight_grams(
        {"source_attributes": [{"name": "毛重", "value": "400g"}]}
    ) == [400.0]

    assert weight_limit_violation({"title": "无重量"}, 1000) is None
    assert weight_limit_violation({"weight_text": "800g"}, 1000) is None
    heavy = weight_limit_violation({"weight_text": "1.5kg"}, 1000)
    assert heavy is not None
    assert heavy["grams"] == 1500
    assert "1.5kg" in heavy["display"]
    message = weight_limit_message({"weight_text": "1.5kg"}, 1000)
    assert message is not None and "超过上限" in message


def test_weight_filter_api_round_trip(tmp_path: Path) -> None:
    database_path = tmp_path / "workbench.sqlite3"
    init_db(database_path)
    app = FastAPI()
    app.include_router(create_router(database_path))
    app.dependency_overrides[actor_from_authorization] = lambda: Actor("tester", "tester", "admin")
    client = TestClient(app)

    assert client.get("/desktop/basic-settings/weight-filter").json() == {
        "ok": True,
        "enabled": False,
        "max_grams": None,
    }

    saved = client.put(
        "/desktop/basic-settings/weight-filter",
        json={"enabled": True, "max_grams": 800},
    )
    assert saved.status_code == 200
    assert saved.json()["enabled"] is True
    assert saved.json()["max_grams"] == 800
    # 写入后所有模块共用同一份落库设置。
    assert read_weight_filter(database_path) == {"enabled": True, "max_grams": 800}
    assert active_weight_limit(database_path) == 800
    assert client.get("/desktop/basic-settings/weight-filter").json()["max_grams"] == 800

    # 关闭开关后不再过滤，但上限值保留。
    disabled = client.put(
        "/desktop/basic-settings/weight-filter",
        json={"enabled": False, "max_grams": 800},
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert active_weight_limit(database_path) is None

    # 启用但没有上限 / 上限非法时拒绝保存。
    assert (
        client.put(
            "/desktop/basic-settings/weight-filter",
            json={"enabled": True, "max_grams": None},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/desktop/basic-settings/weight-filter",
            json={"enabled": True, "max_grams": -5},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/desktop/basic-settings/weight-filter",
            json={"enabled": True, "max_grams": 2_000_000},
        ).status_code
        == 422
    )


def test_shop_worker_skips_overweight_but_keeps_items_without_weight(tmp_path: Path) -> None:
    database_path = tmp_path / "runtime.sqlite3"
    init_db(database_path)
    save_weight_filter(database_path, enabled=True, max_grams=500)
    repository = ShopCollectionRepository(database_path)
    repository.create_batch(
        batch_id="batch-weight", workspace_id="default", actor_id="actor-a", shop_sid="b2b-shop"
    )

    items = [
        {"offer_id": "heavy", "title": "超重商品", "weight": "1.2kg"},
        {"offer_id": "light", "title": "轻商品", "weight": "300g"},
        {"offer_id": "unknown", "title": "无重量商品"},
    ]

    class Provider:
        def search_shop(self, seller_nick: str, page: int):
            return type(
                "Result",
                (),
                {
                    "ok": True,
                    "response": {"items": items, "has_next": False},
                    "error": None,
                    "audits": (),
                },
            )()

        def get_item_detail(self, offer_id: str):
            item = next(entry for entry in items if entry["offer_id"] == offer_id)
            return type(
                "Result",
                (),
                {"ok": True, "response": item, "error": None, "audits": ()},
            )()

    intakes: list[str] = []

    def _normalizer(item, result):
        candidate = {
            "candidate_id": f"1688:{item.offer_id}",
            "offer_id": item.offer_id,
            "source_platform": "1688",
            "source_url": item.source_url,
            "source_title": result.response["title"],
        }
        if result.response.get("weight"):
            candidate["weight_text"] = result.response["weight"]
        return candidate

    worker = ShopCollectionWorker(
        repository=repository,
        provider_config_resolver=lambda actor: {"enabled": True},
        provider_factory=lambda config: Provider(),
        intake_shop_candidate=lambda **payload: (
            intakes.append(payload["candidate"]["candidate_id"])
            or {"action": "created", "draft": {"draft_id": payload["candidate"]["candidate_id"]}}
        ),
        page_normalizer=lambda payload, evidence=None: payload,
        detail_normalizer=_normalizer,
    )

    worker.process_batch("batch-weight")

    assert sorted(intakes) == ["1688:light", "1688:unknown"]
    batch = repository.get_batch(workspace_id="default", batch_id="batch-weight")
    assert batch.status == "completed"
    assert batch.discovered_count == 3
    assert batch.skipped_count == 1


def test_plugin_onebound_capture_skips_overweight_items(tmp_path: Path) -> None:
    from wh_local.data_collection.plugin_onebound_capture import (
        PluginOneBoundCaptureDependencies,
        register_plugin_onebound_capture_routes,
    )

    database_path = tmp_path / "runtime.sqlite3"
    init_db(database_path)
    save_weight_filter(database_path, enabled=True, max_grams=500)

    class Provider:
        def get_item_detail(self, offer_id: str):
            weight = "1.2kg" if offer_id == "12345678" else ""
            return type(
                "Result",
                (),
                {
                    "ok": True,
                    "response": {
                        "item": {
                            "offer_id": offer_id,
                            "detail_url": f"https://detail.1688.com/offer/{offer_id}.html",
                            "title": f"商品 {offer_id}",
                            "weight": weight,
                            "main_image_url": "https://img.example.com/main.jpg",
                            "sku": {"sku": [{"sku_id": f"{offer_id}-sku", "price": "10.0"}]},
                        }
                    },
                    "audit": None,
                },
            )()

    class Drafts:
        def __init__(self) -> None:
            self.intakes: list[dict] = []
            self.materialized: list[str] = []

        @property
        def repository(self):
            return self

        def draft_by_candidate(self, candidate_id: str, workspace_id: str):
            return None

        def intake_shop_candidate(self, *, batch_id: str, workspace_id: str, candidate: dict, **_kwargs: object):
            self.intakes.append(candidate)
            return {"action": "created", "draft": {"id": 1}}

        @property
        def media_assets(self):
            return self

        def materialize_until_idle(self, *, workspace_id: str):
            self.materialized.append(workspace_id)
            return {"materialized": 0}

    queue = DataCollectionPluginQueue(tmp_path / "plugin.sqlite3")
    session = queue.create_session(actor_id="actor-1", workspace_id="workspace-1")
    drafts = Drafts()
    router = APIRouter()
    register_plugin_onebound_capture_routes(
        router,
        PluginOneBoundCaptureDependencies(
            plugin_queue=queue,
            provider_config_resolver=lambda _actor: {
                "api_key": "key",
                "api_secret": "secret",
                "base_url": "https://api.example.com",
            },
            provider_factory=lambda _config: Provider(),
            draft_writer=drafts,
            database_path=database_path,
        ),
    )
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    token = session["session_token"]
    links = [
        "https://detail.1688.com/offer/12345678.html",
        "https://detail.1688.com/offer/87654321.html",
    ]
    prepared = client.post(
        "/plugin/product-capture/onebound-batches/prepare",
        json={
            "session_token": token,
            "page_url": "https://detail.1688.com/offer/12345678.html",
            "source_urls": links,
        },
    ).json()
    start_payload = {"session_token": token, "batch_token": prepared["batch_token"]}
    assert client.post("/plugin/product-capture/onebound-batches/start", json=start_payload).status_code == 200

    skipped = client.post(
        "/plugin/product-capture/onebound-batches/item",
        json={**start_payload, "source_url": links[0]},
    )
    kept = client.post(
        "/plugin/product-capture/onebound-batches/item",
        json={**start_payload, "source_url": links[1]},
    )

    assert skipped.status_code == 200
    assert skipped.json()["outcome"] == "skipped"
    assert skipped.json()["error_code"] == "weight_limit"
    assert "超过上限" in skipped.json()["statusText"]
    # 没有准确重量的商品照常保留为候选。
    assert kept.status_code == 200
    assert kept.json()["outcome"] == "succeeded"
    assert drafts.intakes == []


def test_product_processing_list_drafts_exposes_weight_label(tmp_path: Path) -> None:
    database_path = tmp_path / "workbench.sqlite3"
    init_db(database_path)
    service = ProductProcessingService(
        ProductProcessingRepository(create_database(f"sqlite:///{database_path}")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    tagged, _ = service.create_draft(
        {"source_type": "manual", "title": "有重量商品", "weight_text": "重量 350g"},
        workspace_id="local",
    )
    untagged, _ = service.create_draft(
        {"source_type": "manual", "title": "无重量商品"},
        workspace_id="local",
    )
    ranged, _ = service.create_draft(
        {
            "source_type": "manual",
            "title": "变体重量商品",
            "weight_text": "0.5kg",
            "source_variant_records": [{"weight_kg": 1.2}],
        },
        workspace_id="local",
    )

    listed = service.list_drafts("draft", 100, 0, summary=True, workspace_id="local")["drafts"]
    by_id = {draft["id"]: draft for draft in listed}
    assert by_id[tagged["id"]]["weight_label"] == "350g"
    # 没有准确重量的草稿不给重量标签。
    assert by_id[untagged["id"]]["weight_label"] is None
    assert by_id[ranged["id"]]["weight_label"] == "500g~1.2kg"
