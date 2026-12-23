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
from wh_local.sensitive_words import (
    candidate_matches_sensitive_word,
    draft_title_texts,
    match_sensitive_word,
    normalize_sensitive_words,
    read_sensitive_words,
    save_sensitive_words,
)


def test_normalize_and_match_helpers() -> None:
    words = normalize_sensitive_words([" 光 ", "光", "DIY", "diy", "", "定制  款"])
    assert words == ["光", "DIY", "定制 款"]

    assert match_sensitive_word(["LED 灯光带"], words) == "光"
    assert match_sensitive_word(["支持 diy 打印"], words) == "DIY"
    assert match_sensitive_word(["普通水杯"], words) == ""
    assert candidate_matches_sensitive_word({"title": "定制 款水杯"}, words) == "定制 款"
    assert candidate_matches_sensitive_word({"title": "可定制水杯"}, words) == ""
    assert candidate_matches_sensitive_word({"source_title": "DIY 摆件"}, words) == "DIY"
    assert draft_title_texts({"title": "电热杯"}) == ["电热杯"]
    assert draft_title_texts({"title": "", "product_name": "", "raw_payload": {"source_title": "灯光"}}) == ["灯光"]


def test_sensitive_words_api_round_trip(tmp_path: Path) -> None:
    database_path = tmp_path / "workbench.sqlite3"
    init_db(database_path)
    app = FastAPI()
    app.include_router(create_router(database_path))
    app.dependency_overrides[actor_from_authorization] = lambda: Actor("tester", "tester", "admin")
    client = TestClient(app)

    assert client.get("/desktop/basic-settings/sensitive-words").json() == {"ok": True, "words": []}

    saved = client.put(
        "/desktop/basic-settings/sensitive-words",
        json={"words": ["光", "电", "DIY", "diy", "", " 定制 "]},
    )
    assert saved.status_code == 200
    assert saved.json()["words"] == ["光", "电", "DIY", "定制"]
    # 写入后所有模块共用同一份落库词表。
    assert read_sensitive_words(database_path) == ["光", "电", "DIY", "定制"]
    assert client.get("/desktop/basic-settings/sensitive-words").json()["words"] == ["光", "电", "DIY", "定制"]

    # 传空列表表示清空词库。
    cleared = client.put("/desktop/basic-settings/sensitive-words", json={"words": []})
    assert cleared.json()["words"] == []
    assert read_sensitive_words(database_path) == []


def test_shop_worker_skips_candidates_hitting_sensitive_words(tmp_path: Path) -> None:
    database_path = tmp_path / "runtime.sqlite3"
    init_db(database_path)
    save_sensitive_words(database_path, ["定制"])
    repository = ShopCollectionRepository(database_path)
    repository.create_batch(
        batch_id="batch-sensitive", workspace_id="default", actor_id="actor-a", shop_sid="b2b-shop"
    )

    class Provider:
        def search_shop(self, seller_nick: str, page: int):
            return type(
                "Result",
                (),
                {
                    "ok": True,
                    "response": {
                        "items": [
                            {"offer_id": "1", "title": "普通水杯"},
                            {"offer_id": "2", "title": "定制图案水杯"},
                        ],
                        "has_next": False,
                    },
                    "error": None,
                    "audits": (),
                },
            )()

        def get_item_detail(self, offer_id: str):
            title = "定制图案水杯" if offer_id == "2" else "普通水杯"
            return type(
                "Result",
                (),
                {"ok": True, "response": {"offer_id": offer_id, "title": title}, "error": None, "audits": ()},
            )()

    intakes: list[str] = []
    worker = ShopCollectionWorker(
        repository=repository,
        provider_config_resolver=lambda actor: {"enabled": True},
        provider_factory=lambda config: Provider(),
        intake_shop_candidate=lambda **payload: (
            intakes.append(payload["candidate"]["candidate_id"])
            or {"action": "created", "draft": {"draft_id": payload["candidate"]["candidate_id"]}}
        ),
        page_normalizer=lambda payload, evidence=None: payload,
        detail_normalizer=lambda item, result: {
            "candidate_id": f"1688:{item.offer_id}",
            "offer_id": item.offer_id,
            "source_platform": "1688",
            "source_url": item.source_url,
            "source_title": result.response["title"],
        },
    )

    worker.process_batch("batch-sensitive")

    assert intakes == ["1688:1"]
    batch = repository.get_batch(workspace_id="default", batch_id="batch-sensitive")
    assert batch.status == "completed"
    assert batch.discovered_count == 2


def test_plugin_onebound_capture_filters_sensitive_titles(tmp_path: Path) -> None:
    from wh_local.data_collection.plugin_onebound_capture import (
        PluginOneBoundCaptureDependencies,
        register_plugin_onebound_capture_routes,
    )

    database_path = tmp_path / "runtime.sqlite3"
    init_db(database_path)
    save_sensitive_words(database_path, ["定制", "DIY"])

    class Provider:
        def get_item_detail(self, offer_id: str):
            title = "定制图案水杯" if offer_id == "12345678" else "普通透明水杯"
            return type(
                "Result",
                (),
                {
                    "ok": True,
                    "response": {
                        "item": {
                            "offer_id": offer_id,
                            "detail_url": f"https://detail.1688.com/offer/{offer_id}.html",
                            "title": title,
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

    filtered = client.post(
        "/plugin/product-capture/onebound-batches/item",
        json={**start_payload, "source_url": links[0]},
    )
    allowed = client.post(
        "/plugin/product-capture/onebound-batches/item",
        json={**start_payload, "source_url": links[1]},
    )

    assert filtered.status_code == 200
    assert filtered.json()["outcome"] == "skipped"
    assert filtered.json()["error_code"] == "sensitive_word"
    assert "定制" in filtered.json()["statusText"]
    assert allowed.json()["outcome"] == "succeeded"
    # 被过滤的商品不进入草稿池。
    assert drafts.intakes == []


def test_product_processing_purges_sensitive_drafts_and_restores(tmp_path: Path) -> None:
    database_path = tmp_path / "workbench.sqlite3"
    init_db(database_path)
    save_sensitive_words(database_path, ["光", "电", "DIY", "定制"])
    service = ProductProcessingService(
        ProductProcessingRepository(create_database(f"sqlite:///{database_path}")),
        ProductProcessingAssets(tmp_path / "assets"),
    )
    keep, _ = service.create_draft({"source_type": "manual", "title": "普通陶瓷杯"}, workspace_id="local")
    light, _ = service.create_draft({"source_type": "manual", "title": "LED 灯光摆件"}, workspace_id="local")
    diy, _ = service.create_draft({"source_type": "manual", "title": "diy 手工饰品"}, workspace_id="local")
    done, _ = service.create_draft({"source_type": "manual", "title": "定制款已完成"}, workspace_id="local")
    service.repository.mark_drafts_status([done["id"]], "processed", workspace_id="local")

    result = service.purge_sensitive_drafts(workspace_id="local")

    assert result["deleted_count"] == 2
    assert set(result["ids"]) == {light["id"], diy["id"]}
    assert {item["word"] for item in result["matched"]} == {"光", "DIY"}
    pending = {draft["id"] for draft in service.list_drafts("draft", 100, 0, summary=True, workspace_id="local")["drafts"]}
    assert pending == {keep["id"]}
    # 已完成草稿不在草稿池待处理范围，不被动到。
    processed = {draft["id"] for draft in service.list_drafts("processed", 100, 0, summary=True, workspace_id="local")["drafts"]}
    assert processed == {done["id"]}
    # 软删后可撤回。
    service.repository.restore_drafts([light["id"], diy["id"]], workspace_id="local")
    restored = {draft["id"] for draft in service.list_drafts("draft", 100, 0, summary=True, workspace_id="local")["drafts"]}
    assert restored == {keep["id"], light["id"], diy["id"]}
