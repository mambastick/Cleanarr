"""API-level tests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import respx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, ReadTimeout, Request, Response

from cleanarr.api.app import create_app
from cleanarr.api.schemas import JellyfinWebhookPayload
from cleanarr.application import jellyfin_deletion
from cleanarr.application.deletion_events import event_key_for
from cleanarr.application.service import CascadeDeletionService
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.domain import (
    ActionResult,
    ActionStatus,
    FailureReason,
    ItemType,
    JellyfinItem,
    LibraryMediaType,
    MediaDeletionEvent,
    MediaFingerprint,
    OverallStatus,
    ProcessingResult,
    RadarrHistoryRecord,
    RadarrMovie,
    SeerrIssue,
    SeerrMedia,
    SeerrRequest,
    encode_library_resource,
)
from cleanarr.domain.config import GeneralConfig, RadarrServiceConfig, RuntimeConfig
from cleanarr.infrastructure.clients import JellyfinServerClient, NullDownloaderClient, SonarrClient
from cleanarr.infrastructure.container import ServiceContainer
from cleanarr.infrastructure.deletion_repository import SQLiteDeletionRepository
from cleanarr.infrastructure.retention_repository import SqliteRetentionRepository
from cleanarr.infrastructure.settings import Settings
from tests.fakes import (
    FakeDownloaderClient,
    FakeRadarrClient,
    FakeSeerrClient,
    FakeService,
    FakeSonarrClient,
)


@asynccontextmanager
async def app_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Run the application lifespan around an in-process HTTP client."""

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


class FakeAuthService:
    """Minimal auth service for API tests."""

    def resolve_session(self, session_token: str | None) -> str | None:
        if session_token == "session-token":
            return "admin"
        return None

    def get_status(self, session_token: str | None):  # type: ignore[no-untyped-def]
        username = self.resolve_session(session_token)
        return type(
            "Status",
            (),
            {
                "admin_configured": True,
                "requires_registration": False,
                "authenticated": username is not None,
                "username": username,
                "role": "admin" if username else None,
                "csrf_token": "csrf-token" if username else None,
                "sso_enabled": False,
                "sso_mode": "password_only",
                "sso_configured": False,
            },
        )()

    def register_admin(self, *, username: str, password: str):  # type: ignore[no-untyped-def]
        return type(
            "Session",
            (),
            {"username": username, "role": "admin", "token": "session-token", "csrf_token": "csrf-token"},
        )()

    def login(self, *, username: str, password: str, source: str = "unknown"):  # type: ignore[no-untyped-def]
        return type(
            "Session",
            (),
            {"username": username, "role": "admin", "token": "session-token", "csrf_token": "csrf-token"},
        )()

    def verify_csrf_token(self, session_token: str | None, csrf_token: str | None) -> bool:
        return session_token == "session-token" and csrf_token == "csrf-token"

    def logout(self, session_token: str | None) -> None:
        return None


class FakeContainer:
    """Minimal container for API tests."""

    def __init__(self, service: FakeService | CascadeDeletionService, *, db_path: Path) -> None:
        self.settings = Settings.model_construct(
            db_path=str(db_path),
            log_level="INFO",
            dry_run=True,
            webhook_shared_token="secret-token",
            http_timeout_seconds=5.0,
            radarr_url="http://radarr",
            radarr_api_key="radarr-key",
            sonarr_url="http://sonarr",
            sonarr_api_key="sonarr-key",
            seerr_url="http://seerr",
            seerr_api_key="seerr-key",
            downloader_kind="qbittorrent",
            qbittorrent_url="http://qbt",
            qbittorrent_username="user",
            qbittorrent_password="pass",
            admin_shared_token="admin-token",
            config_state_path="/tmp/test-runtime-config.json",
        )
        self.config = RuntimeConfig(
            general=GeneralConfig(
                dry_run=True,
                log_level="INFO",
                webhook_shared_token="secret-token",
                http_timeout_seconds=5.0,
            )
        )
        self.service = service
        self.admin_shared_token = "admin-token"
        self.webhook_shared_token = "secret-token"
        self.config_service = None
        self.auth_service = FakeAuthService()
        self.retention_repository = SqliteRetentionRepository(db_path)

    async def close(self) -> None:
        return None


class FakeJellyfinDeletionClient:
    def __init__(self, items: list[JellyfinItem]) -> None:
        self.items = items
        self.deleted_item_ids: list[str] = []

    async def list_items(self, *, include_types: list[str]) -> list[JellyfinItem]:
        return [item for item in self.items if item.type in include_types]

    async def delete_item(self, item_id: str) -> None:
        self.deleted_item_ids.append(item_id)


@pytest.mark.asyncio
async def test_operational_endpoints_are_authenticated_and_privacy_safe(tmp_path: Path) -> None:
    container = FakeContainer(FakeService(results=[]), db_path=tmp_path / "cleanarr.db")
    container.config = RuntimeConfig(
        general=GeneralConfig(
            dry_run=True,
            webhook_shared_token="webhook-super-secret",
        ),
        radarr=[
            RadarrServiceConfig(
                name="Private Radarr Name",
                url="https://url-user:url-password@radarr.private/api/v3?api_key=query-secret",
                api_key="radarr-super-secret",
            )
        ],
    )
    app = create_app(container=container)
    result = ProcessingResult(
        event=MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="private-media-id",
            name="Top Secret Movie",
            fingerprint=MediaFingerprint(path="/private/media/top-secret.mkv"),
        ),
        status=OverallStatus.PARTIAL_FAILURE,
        actions=(
            ActionResult(
                system="radarr",
                action="delete_movie",
                status=ActionStatus.FAILED,
                message="Failure mentions radarr-super-secret",
                reason=FailureReason.DOWNSTREAM_ERROR,
                details={"url": "https://radarr.private", "api_key": "detail-super-secret"},
            ),
        ),
        correlation_id="0123456789abcdef0123456789abcdef",
    )

    async with app_client(app) as client:
        await app.state.activity_store.record(result)
        app.state.webhook_attempt_store.record(
            outcome="failed",
            http_status=502,
            message="Top Secret Movie failed with webhook-super-secret",
            item_name="Top Secret Movie",
        )
        app.state.health_probe_store.update("Radarr", "healthy", version="5.0.0 secret-version-payload")
        app.state.health_probe_store.update(
            "Attacker supplied service name",
            "healthy",
            version="secret-version-payload",
        )
        unauthorized_metrics = await client.get("/metrics")
        metrics = await client.get("/metrics", headers={"X-Admin-Token": "admin-token"})
        support = await client.get("/api/support/bundle", headers={"X-Admin-Token": "admin-token"})

    assert unauthorized_metrics.status_code in {401, 403}
    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert 'cleanarr_configured_services{service="radarr"} 1' in metrics.text
    assert 'cleanarr_retained_operations{item_type="Movie",status="partial_failure"} 1' in metrics.text
    assert support.status_code == 200
    assert support.json()["recent_errors"][0]["correlation_id"] == "0123456789abcdef0123456789abcdef"
    assert support.json()["recent_errors"][0]["actions"] == [
        {
            "system": "radarr",
            "action": "delete_movie",
            "status": "failed",
            "reason": "downstream_error",
        }
    ]
    combined = metrics.text + support.text
    for sensitive_value in (
        "Top Secret Movie",
        "private-media-id",
        "/private/media/top-secret.mkv",
        "Private Radarr Name",
        "radarr.private",
        "url-password",
        "query-secret",
        "radarr-super-secret",
        "webhook-super-secret",
        "detail-super-secret",
        "Attacker supplied service name",
        "secret-version-payload",
    ):
        assert sensitive_value not in combined


@pytest.mark.asyncio
async def test_manual_delete_requires_and_persists_exact_preflight(tmp_path: Path) -> None:
    service = FakeService(results=[])
    container = FakeContainer(service, db_path=tmp_path / "cleanarr.db")
    radarr = FakeRadarrClient(
        movies=[
            RadarrMovie(
                id=7,
                title="Preflight Movie",
                path="/media/preflight-movie",
                tmdb_id=700,
                imdb_id="tt700",
            )
        ],
        history_by_movie={
            7: [
                RadarrHistoryRecord(
                    id=70,
                    movie_id=7,
                    event_type="grabbed",
                    download_id="HASH700",
                    imported_path=None,
                )
            ]
        },
    )
    sonarr = FakeSonarrClient(
        series=[],
        history_by_series={},
        episodes_by_series={},
        episode_files_by_series={},
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(id=1, media_type="movie", tmdb_id=700, tvdb_id=None, imdb_id="tt700", jellyfin_media_id=None)
        ],
        requests=[],
        issues=[],
    )
    downloader = FakeDownloaderClient(existing_hashes={"HASH700"})
    container.radarr = radarr  # type: ignore[attr-defined]
    container.sonarr = sonarr  # type: ignore[attr-defined]
    container.seerr = seerr  # type: ignore[attr-defined]
    container.downloader = downloader  # type: ignore[attr-defined]
    container.strategy_factory = DeletionStrategyFactory(  # type: ignore[attr-defined]
        dry_run=True,
        logger=logging.getLogger("tests.integration.manual-delete"),
        radarr=radarr,
        sonarr=sonarr,
        seerr=seerr,
        downloader=downloader,
    )
    app = create_app(container=container)
    request = {"item_type": "Movie", "radarr_movie_id": 7, "display_name": "Selected Jellyfin title"}
    headers = {"X-Admin-Token": "admin-token"}

    async with app_client(app) as client:
        preview = await client.post(
            "/api/actions/delete/preview",
            headers=headers,
            json=request,
        )
        unconfirmed = await client.post(
            "/api/actions/delete/jobs",
            headers=headers,
            json=request,
        )
        unconfirmed_legacy = await client.post(
            "/api/actions/delete",
            headers=headers,
            json=request,
        )
        queued_payload = {
            **request,
            "confirmed_plan_hash": preview.json()["plan_hash"],
            "idempotency_key": str(uuid4()),
        }
        queued = await client.post(
            "/api/actions/delete/jobs",
            headers=headers,
            json=queued_payload,
        )
        duplicate_one, duplicate_two = await asyncio.gather(
            client.post("/api/actions/delete/jobs", headers=headers, json=queued_payload),
            client.post("/api/actions/delete/jobs", headers=headers, json=queued_payload),
        )
        conflict = await client.post(
            "/api/actions/delete/jobs",
            headers=headers,
            json={**queued_payload, "radarr_movie_id": 8},
        )
        batch_preview = await client.post(
            "/api/actions/delete/batches/preview",
            headers=headers,
            json={"children": [request]},
        )
        batch_unauthorized = await client.post("/api/actions/delete/batches/preview", json={"children": [request]})
        batch_payload = {
            "children": [request],
            "idempotency_key": str(uuid4()),
            "confirmed_batch_hash": batch_preview.json()["batch_hash"],
            "confirmed_item_count": 1,
        }
        batch_queued = await client.post("/api/actions/delete/batches", headers=headers, json=batch_payload)
        batch_conflict = await client.post(
            "/api/actions/delete/batches",
            headers=headers,
            json={**batch_payload, "children": [{**request, "radarr_movie_id": 8}]},
        )
        batch_too_many = await client.post(
            "/api/actions/delete/batches/preview",
            headers=headers,
            json={"children": [request] * 51},
        )

        for _ in range(100):
            job = await client.get(
                f"/api/actions/delete/jobs/{queued.json()['id']}",
                headers=headers,
            )
            if job.json()["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("manual deletion job did not complete")
        dashboard = await client.get("/api/dashboard", headers=headers)
        batch_detail = await client.get(f"/api/actions/delete/batches/{batch_queued.json()['id']}", headers=headers)
        batch_list = await client.get("/api/actions/delete/batches?limit=1", headers=headers)

    assert preview.status_code == 200
    assert preview.json()["plan"]["item_id"] == "manual:radarr:7"
    assert preview.json()["plan"]["fingerprint"]["path"] == "/media/preflight-movie"
    assert any(action["details"].get("hash") == "HASH700" for action in preview.json()["plan"]["actions"])
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["detail"]["code"] == "idempotency_key_required"
    assert unconfirmed_legacy.status_code == 409
    assert unconfirmed_legacy.json()["detail"]["code"] == "confirmation_required"
    assert queued.status_code == 202
    assert queued.json()["display_name"] == "Selected Jellyfin title"
    assert duplicate_one.status_code == duplicate_two.status_code == 202
    assert duplicate_one.json()["id"] == duplicate_two.json()["id"] == queued.json()["id"]
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "idempotency_key_conflict"
    assert batch_unauthorized.status_code in {401, 403}
    assert batch_preview.status_code == 200
    assert batch_preview.json()["ready_count"] == 1
    assert batch_queued.status_code == 202
    assert batch_conflict.status_code == 409
    assert batch_conflict.json()["detail"]["code"] == "idempotency_key_conflict"
    assert batch_too_many.status_code == 422
    assert batch_detail.status_code == 200
    assert batch_list.status_code == 200
    assert batch_list.json()["batches"][0]["id"] == batch_queued.json()["id"]
    assert job.json()["attempt_count"] == 1
    persisted_preflight = job.json()["preflight"]
    original_plan = preview.json()["plan"]
    assert {key: value for key, value in persisted_preflight.items() if key != "correlation_id"} == {
        key: value for key, value in original_plan.items() if key != "correlation_id"
    }
    assert persisted_preflight["correlation_id"]
    assert persisted_preflight["display_name"] == "Selected Jellyfin title"
    assert job.json()["result"]["display_name"] == "Selected Jellyfin title"
    assert dashboard.status_code == 200
    assert dashboard.json()["recent_activity"][0]["result"]["display_name"] == "Selected Jellyfin title"
    assert radarr.deleted_movie_ids == []
    assert downloader.deleted_hashes == []


@pytest.mark.asyncio
async def test_manual_delete_without_arr_history_hash_cannot_be_confirmed(tmp_path: Path) -> None:
    container = FakeContainer(FakeService(results=[]), db_path=tmp_path / "cleanarr.db")
    container.config = RuntimeConfig(general=GeneralConfig(dry_run=False))
    radarr = FakeRadarrClient(
        movies=[
            RadarrMovie(
                id=7,
                title="Disposable movie",
                path="/test/movie",
                tmdb_id=700,
                imdb_id=None,
                size_on_disk=1024,
                has_file=True,
            )
        ],
        history_by_movie={7: []},
    )
    sonarr = FakeSonarrClient(
        series=[],
        history_by_series={},
        episodes_by_series={},
        episode_files_by_series={},
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(
                id=1,
                media_type="movie",
                tmdb_id=700,
                tvdb_id=None,
                imdb_id=None,
                jellyfin_media_id=None,
            )
        ],
        requests=[],
        issues=[],
    )
    downloader = FakeDownloaderClient(existing_hashes=set())
    container.radarr = radarr  # type: ignore[attr-defined]
    container.sonarr = sonarr  # type: ignore[attr-defined]
    container.seerr = seerr  # type: ignore[attr-defined]
    container.downloader = downloader  # type: ignore[attr-defined]
    container.strategy_factory = DeletionStrategyFactory(  # type: ignore[attr-defined]
        dry_run=False,
        logger=logging.getLogger("tests.integration.missing-arr-hash"),
        radarr=radarr,
        sonarr=sonarr,
        seerr=seerr,
        downloader=downloader,
    )
    app = create_app(container=container)
    headers = {"X-Admin-Token": "admin-token"}
    request = {"item_type": "Movie", "radarr_movie_id": 7, "display_name": "Disposable movie"}

    async with app_client(app) as client:
        preview = await client.post("/api/actions/delete/preview", headers=headers, json=request)
        submitted = await client.post(
            "/api/actions/delete/jobs",
            headers=headers,
            json={
                **request,
                "confirmed_plan_hash": preview.json()["plan_hash"],
                "idempotency_key": str(uuid4()),
            },
        )

    assert preview.status_code == 200
    assert any(
        action["system"] == "downloader"
        and action["status"] == "skipped"
        and action["reason"] == "missing_download_history"
        for action in preview.json()["plan"]["actions"]
    )
    assert submitted.status_code == 409
    assert submitted.json()["detail"]["code"] == "unsafe_plan"
    assert radarr.deleted_movie_ids == []
    assert seerr.deleted_media_ids == []


@pytest.mark.asyncio
async def test_jellyfin_only_movie_preview_is_narrow_and_mutation_free(tmp_path: Path) -> None:
    container = FakeContainer(FakeService(results=[]), db_path=tmp_path / "cleanarr.db")
    container.radarr = FakeRadarrClient(movies=[], history_by_movie={})  # type: ignore[attr-defined]
    jellyfin = FakeJellyfinDeletionClient(
        [JellyfinItem(id="jf-direct", name="Direct movie", type="Movie", tmdb_id=700)]
    )
    container.jellyfin_server = jellyfin  # type: ignore[attr-defined]
    app = create_app(container=container)

    async with app_client(app) as client:
        preview = await client.post(
            "/api/actions/delete/preview",
            headers={"X-Admin-Token": "admin-token"},
            json={"item_type": "Movie", "jellyfin_item_id": "jf-direct", "jellyfin_only": True},
        )

    assert preview.status_code == 200
    assert preview.json()["plan"]["actions"] == [
        {
            "system": "jellyfin",
            "action": "delete_item",
            "status": "dry_run",
            "message": "Would remove only the selected movie from Jellyfin. No Arr or torrent records will change.",
            "reason": None,
            "details": {"jellyfin_item_id": "jf-direct", "scope": "jellyfin_only"},
        }
    ]
    assert jellyfin.deleted_item_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "job_status", "action_status", "reason", "catalogue_state", "reads"),
    [
        ("ack", "completed", "deleted", None, None, 0),
        ("late_absent", "completed", "already_absent", "jellyfin_absent_after_response_loss", "absent", 2),
        ("gateway_timeout", "completed", "already_absent", "jellyfin_absent_after_response_loss", "absent", 1),
        ("present", "failed", "failed", "jellyfin_delete_outcome_unknown", "present", 3),
        ("unavailable", "failed", "failed", "jellyfin_delete_outcome_unknown", "unverified", 3),
        ("ambiguous", "failed", "failed", "jellyfin_delete_outcome_unknown", "unverified", 3),
    ],
)
async def test_jellyfin_only_job_reconciles_a_lost_delete_response_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    job_status: str,
    action_status: str,
    reason: str | None,
    catalogue_state: str | None,
    reads: int,
) -> None:
    monkeypatch.setattr(jellyfin_deletion, "_RECHECK_DELAYS_SECONDS", (0, 0, 0))
    item_id, server_id = uuid4().hex, uuid4().hex
    container = FakeContainer(FakeService(results=[]), db_path=tmp_path / "cleanarr.db")
    container.config.general.dry_run = False
    jellyfin = JellyfinServerClient(base_url="http://jellyfin", api_key="test-key", timeout_seconds=0.1)
    container.jellyfin_server = jellyfin  # type: ignore[attr-defined]
    item = {"Id": item_id, "Name": "Disposable movie", "Type": "Movie"}
    lookup_ids = []

    def list_items(request: Request) -> Response:
        ids = request.url.params.get("Ids")
        if ids is None:
            return Response(200, json={"Items": [item], "TotalRecordCount": 1})
        lookup_ids.append(ids)
        if outcome == "gateway_timeout" or (outcome == "late_absent" and len(lookup_ids) == 2):
            return Response(200, json={"Items": [], "TotalRecordCount": 0})
        if outcome == "unavailable":
            return Response(503)
        if outcome == "ambiguous":
            return Response(200, json={"Items": [], "TotalRecordCount": 1})
        return Response(200, json={"Items": [item], "TotalRecordCount": 1})

    def delete_item(request: Request) -> Response:
        if outcome == "ack":
            return Response(204)
        if outcome == "gateway_timeout":
            return Response(504)
        raise ReadTimeout("a lost response", request=request)

    app = create_app(container=container)
    request = {"item_type": "Movie", "jellyfin_item_id": item_id, "jellyfin_only": True}
    headers = {"X-Admin-Token": "admin-token"}
    try:
        with respx.mock(assert_all_called=True) as http:
            http.get("http://jellyfin/System/Info").respond(200, json={"Id": server_id})
            http.get(host="jellyfin", path="/Items").mock(side_effect=list_items)
            deletion = http.delete(f"http://jellyfin/Items/{item_id}").mock(side_effect=delete_item)
            async with app_client(app) as client:
                preview = await client.post("/api/actions/delete/preview", headers=headers, json=request)
                assert preview.status_code == 200
                queued = await client.post(
                    "/api/actions/delete/jobs",
                    headers=headers,
                    json={
                        **request,
                        "confirmed_plan_hash": preview.json()["plan_hash"],
                        "idempotency_key": str(uuid4()),
                    },
                )
                assert queued.status_code == 202
                async with asyncio.timeout(4):
                    while True:
                        value = await client.get(f"/api/actions/delete/jobs/{queued.json()['id']}", headers=headers)
                        result = value.json()
                        if result["status"] in {"completed", "failed"}:
                            break
                        await asyncio.sleep(0.01)
            action = result["result"]["actions"][0]
            assert result["status"] == job_status
            assert result["attempt_count"] == 1
            assert result["next_retry_at"] is None
            assert action["status"] == action_status
            assert action["reason"] == reason
            assert action["details"].get("catalogue_state") == catalogue_state
            assert action["details"]["jellyfin_server_id"] == server_id
            assert action["details"]["delete_outcome"] == ("acknowledged" if outcome == "ack" else "timeout")
            if outcome == "gateway_timeout":
                assert action["details"]["delete_http_status"] == 504
            assert lookup_ids == [item_id] * reads
            assert deletion.call_count == 1
    finally:
        await jellyfin.close()


@pytest.mark.asyncio
async def test_jellyfin_webhook_arriving_before_manual_result_is_correlated_and_deduplicated(tmp_path: Path) -> None:
    item_id, server_id = uuid4().hex, uuid4().hex
    started_delete = asyncio.Event()
    respond_to_delete = asyncio.Event()

    class BlockingDelete(FakeJellyfinDeletionClient):
        async def get_server_id(self) -> str:
            return server_id

        async def delete_item(self, item_id: str) -> None:
            await super().delete_item(item_id)
            started_delete.set()
            await respond_to_delete.wait()

    base = {
        "notification_type": "ItemDeleted",
        "item_type": "Movie",
        "item_id": item_id,
        "name": "Disposable movie",
        "jellyfin_server_id": server_id,
    }
    external = {**base, "jellyfin_server_id": uuid4().hex}
    external_event = JellyfinWebhookPayload.model_validate(external).to_domain()
    service = FakeService(results=[ProcessingResult(event=external_event, status=OverallStatus.SUCCESS, actions=())])
    container = FakeContainer(service, db_path=tmp_path / "cleanarr.db")
    container.config.general.dry_run = False
    jellyfin = BlockingDelete([JellyfinItem(id=item_id, name="Disposable movie", type="Movie")])
    container.jellyfin_server = jellyfin  # type: ignore[attr-defined]
    app = create_app(container=container)
    request = {"item_type": "Movie", "jellyfin_item_id": item_id, "jellyfin_only": True}
    admin = {"X-Admin-Token": "admin-token"}
    webhook = {"X-Webhook-Token": "secret-token"}

    async with app_client(app) as client:
        preview = await client.post("/api/actions/delete/preview", headers=admin, json=request)
        confirmed = {**request, "confirmed_plan_hash": preview.json()["plan_hash"]}
        async with asyncio.timeout(4):
            async with asyncio.TaskGroup() as tasks:
                deletion = tasks.create_task(client.post("/api/actions/delete", headers=admin, json=confirmed))
                await started_delete.wait()
                payload = {**base, "occurred_at": datetime.now(UTC).isoformat()}
                delivery = tasks.create_task(client.post("/webhook/jellyfin", json=payload, headers=webhook))
                await asyncio.sleep(0)
                assert not delivery.done()
                respond_to_delete.set()

        result = deletion.result()
        echo = delivery.result()
        assert result.status_code == echo.status_code == 200
        assert echo.json()["results"][0]["correlation_id"] == result.json()["correlation_id"]
        assert echo.json()["results"][0]["actions"][0]["action"] == "correlate_manual_deletion"
        assert len(await app.state.activity_store.snapshot()) == 1
        assert service.seen_events == []

        duplicate = await client.post("/webhook/jellyfin", json=payload, headers=webhook)
        assert duplicate.json() == echo.json()
        delivery_external = await client.post("/webhook/jellyfin", json={**payload, **external}, headers=webhook)
        assert delivery_external.status_code == 200
        assert len(service.seen_events) == 1
        assert service.seen_events[0].jellyfin_server_id == external["jellyfin_server_id"]
        assert len(await app.state.activity_store.snapshot()) == 2
        assert jellyfin.deleted_item_ids == [item_id]


@pytest.mark.asyncio
async def test_library_resource_mismatch_fails_before_deletion_preflight(tmp_path: Path) -> None:
    service = FakeService(results=[])
    container = FakeContainer(service, db_path=tmp_path / "cleanarr.db")
    container.config = RuntimeConfig(
        general=container.config.general,
        radarr=[
            RadarrServiceConfig(
                id="radarr-one",
                name="Radarr",
                url="http://radarr/api/v3",
                api_key="key",
            )
        ],
    )
    radarr = FakeRadarrClient(
        movies=[RadarrMovie(id=7, title="Stable Movie", path="/media/stable", tmdb_id=700, imdb_id=None)],
        history_by_movie={7: []},
    )
    container.radarr = radarr  # type: ignore[attr-defined]
    container.sonarr = FakeSonarrClient(  # type: ignore[attr-defined]
        series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={}
    )
    container.seerr = FakeSeerrClient(media=[], requests=[], issues=[])  # type: ignore[attr-defined]
    container.downloader = FakeDownloaderClient(existing_hashes=set())  # type: ignore[attr-defined]
    container.strategy_factory = DeletionStrategyFactory(  # type: ignore[attr-defined]
        dry_run=True,
        logger=logging.getLogger("tests.integration.stable-library-id"),
        radarr=container.radarr,  # type: ignore[attr-defined]
        sonarr=container.sonarr,  # type: ignore[attr-defined]
        seerr=container.seerr,  # type: ignore[attr-defined]
        downloader=container.downloader,  # type: ignore[attr-defined]
    )
    app = create_app(container=container)
    headers = {"X-Admin-Token": "admin-token"}
    valid_resource = encode_library_resource(LibraryMediaType.MOVIE, "radarr-one", 7)

    async with app_client(app) as client:
        legacy = await client.post(
            "/api/actions/delete/preview",
            headers=headers,
            json={"item_type": "Movie", "radarr_movie_id": 7},
        )
        valid = await client.post(
            "/api/actions/delete/preview",
            headers=headers,
            json={
                "item_type": "Movie",
                "radarr_movie_id": 7,
                "library_resource_id": valid_resource,
            },
        )
        changed = await client.post(
            "/api/actions/delete/preview",
            headers=headers,
            json={
                "item_type": "Movie",
                "radarr_movie_id": 7,
                "library_resource_id": encode_library_resource(LibraryMediaType.MOVIE, "radarr-one", 8),
            },
        )

    assert legacy.status_code == 200
    assert valid.status_code == 200
    assert changed.status_code == 409
    assert changed.json()["detail"]["code"] == "library_item_changed"
    assert radarr.deleted_movie_ids == []


@pytest.mark.asyncio
async def test_webhook_endpoint_accepts_array_payloads(tmp_path: Path) -> None:
    result = ProcessingResult(
        event=MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="m1",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=1),
        ),
        status=OverallStatus.SUCCESS,
        actions=(ActionResult(system="radarr", action="delete_movie", status=ActionStatus.DELETED, message="ok"),),
    )
    service = FakeService(results=[result, result])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json=[
                {
                    "notification_type": "ItemDeleted",
                    "item_type": "Movie",
                    "item_id": "m1",
                    "name": "Movie",
                    "tmdb_id": 1,
                },
                {
                    "notification_type": "ItemDeleted",
                    "item_type": "Movie",
                    "item_id": "m2",
                    "name": "Movie 2",
                    "tmdb_id": 2,
                },
            ],
        )

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert len(service.seen_events) == 2


@pytest.mark.asyncio
async def test_webhook_endpoint_suppresses_completed_duplicate_delivery(tmp_path: Path) -> None:
    result = ProcessingResult(
        event=MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="duplicate-movie",
            name="Duplicate Movie",
            fingerprint=MediaFingerprint(tmdb_id=77),
        ),
        status=OverallStatus.SUCCESS,
        actions=(
            ActionResult(
                system="radarr",
                action="delete_movie",
                status=ActionStatus.DELETED,
                message="ok",
            ),
        ),
    )
    service = FakeService(results=[result])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))
    payload = {
        "notification_type": "ItemDeleted",
        "item_type": "Movie",
        "item_id": "duplicate-movie",
        "name": "Duplicate Movie",
        "tmdb_id": 77,
        "occurred_at": "2026-08-12T03:00:00Z",
    }

    async with app_client(app) as client:
        first = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json=payload,
        )
        second = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json=payload,
        )
        dashboard = await client.get("/api/dashboard", headers={"X-Admin-Token": "admin-token"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(service.seen_events) == 1
    assert len(dashboard.json()["recent_activity"]) == 1
    assert "suppressed 1 completed duplicate" in dashboard.json()["webhook_status"]["message"]


@pytest.mark.asyncio
async def test_webhook_restart_blocks_an_incomplete_delivery_without_replaying_it(tmp_path: Path) -> None:
    db_path = tmp_path / "cleanarr.db"
    event = MediaDeletionEvent(
        notification_type="ItemDeleted",
        item_type=ItemType.MOVIE,
        item_id="interrupted-movie",
        name="Private interrupted title",
        fingerprint=MediaFingerprint(tmdb_id=88),
    )
    repository = SQLiteDeletionRepository(db_path)
    repository.initialize()
    repository.mark_webhook_processing(
        event_key_for(event),
        event,
        purge_before=datetime(2026, 8, 25, tzinfo=UTC),
    )
    service = FakeService(results=[])
    app = create_app(container=FakeContainer(service, db_path=db_path))
    payload = {
        "notification_type": "ItemDeleted",
        "item_type": "Movie",
        "item_id": "interrupted-movie",
        "name": "Private interrupted title",
        "tmdb_id": 88,
    }

    async with app_client(app) as client:
        response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json=payload,
        )
        dashboard = await client.get("/api/dashboard", headers={"X-Admin-Token": "admin-token"})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "interrupted_unknown"
    assert service.seen_events == []
    assert "Private interrupted title" not in response.text
    assert dashboard.json()["webhook_status"]["outcome"] == "interrupted_unknown"
    assert dashboard.json()["webhook_status"]["item_name"] is None


@pytest.mark.asyncio
async def test_webhook_endpoint_rejects_bad_token(tmp_path: Path) -> None:
    service = FakeService(results=[])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "bad-token"},
            json={
                "notification_type": "ItemDeleted",
                "item_type": "Movie",
                "item_id": "m1",
                "name": "Movie",
                "tmdb_id": 1,
            },
        )
        dashboard_response = await client.get("/api/dashboard", headers={"X-Admin-Token": "admin-token"})

    assert response.status_code == 401
    assert dashboard_response.status_code == 200
    assert dashboard_response.json()["webhook_status"]["outcome"] == "rejected_auth"
    assert dashboard_response.json()["webhook_status"]["http_status"] == 401


@pytest.mark.asyncio
async def test_dashboard_endpoint_exposes_recent_activity(tmp_path: Path) -> None:
    result = ProcessingResult(
        event=MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.EPISODE,
            item_id="ep1",
            name="Pilot",
            fingerprint=MediaFingerprint(tvdb_id=7),
            season_number=1,
            episode_number=1,
        ),
        status=OverallStatus.PARTIAL_FAILURE,
        actions=(
            ActionResult(system="sonarr", action="unmonitor_episodes", status=ActionStatus.DELETED, message="ok"),
            ActionResult(
                system="downloader",
                action="delete_hash",
                status=ActionStatus.SKIPPED,
                message="pack torrent",
            ),
        ),
    )
    service = FakeService(results=[result])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        webhook_response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json={
                "notification_type": "ItemDeleted",
                "item_type": "Episode",
                "item_id": "ep1",
                "name": "Pilot",
                "tvdb_id": 7,
                "season_number": 1,
                "episode_number": 1,
            },
        )
        dashboard_response = await client.get("/api/dashboard", headers={"X-Admin-Token": "admin-token"})

    assert webhook_response.status_code == 200
    assert dashboard_response.status_code == 200

    payload = dashboard_response.json()
    assert payload["service"]["name"] == "CleanArr"
    assert payload["service"]["dry_run"] is True
    assert payload["downstream"][0]["name"] == "Radarr"
    assert '"notification_type": "{{json_encode NotificationType}}"' in payload["jellyfin_template"]
    assert len(payload["recent_activity"]) == 1
    assert payload["recent_activity"][0]["result"]["item_id"] == "ep1"
    assert payload["recent_activity"][0]["action_summary"]["deleted"] == 1
    assert payload["recent_activity"][0]["action_summary"]["skipped"] == 1
    assert payload["webhook_status"]["outcome"] == "processed"
    assert payload["webhook_status"]["item_name"] == "Pilot"
    assert payload["webhook_status"]["item_type"] == "Episode"
    assert payload["webhook_status"]["result_status"] == "partial_failure"


@pytest.mark.asyncio
async def test_webhook_endpoint_accepts_jellyfin_locale_datetime(tmp_path: Path) -> None:
    result = ProcessingResult(
        event=MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="m-locale",
            name="Locale Movie",
            fingerprint=MediaFingerprint(tmdb_id=14160, imdb_id="tt1049413"),
        ),
        status=OverallStatus.IGNORED,
        actions=(
            ActionResult(
                system="radarr",
                action="resolve_movie",
                status=ActionStatus.SKIPPED,
                message="No strict Radarr movie match was found.",
            ),
        ),
    )
    service = FakeService(results=[result])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json={
                "notification_type": "ItemDeleted",
                "item_type": "Movie",
                "item_id": "m-locale",
                "name": "Locale Movie",
                "tmdb_id": 14160,
                "imdb_id": "tt1049413",
                "occurred_at": "03/14/2026 19:12:34",
            },
        )

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert service.seen_events[0].occurred_at is not None


@pytest.mark.asyncio
async def test_dashboard_endpoint_exposes_invalid_payload_webhook_status(tmp_path: Path) -> None:
    service = FakeService(results=[])
    app = create_app(container=FakeContainer(service, db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        webhook_response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json={"notification_type": "ItemDeleted"},
        )
        dashboard_response = await client.get("/api/dashboard", headers={"X-Admin-Token": "admin-token"})

    assert webhook_response.status_code == 422
    assert dashboard_response.status_code == 200
    assert dashboard_response.json()["webhook_status"]["outcome"] == "invalid_payload"
    assert dashboard_response.json()["webhook_status"]["http_status"] == 422


@pytest.mark.asyncio
async def test_runtime_config_endpoints_persist_and_rebuild(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as client:
        initial = await client.get("/api/config", headers={"X-Admin-Token": "admin-token"})
        create_radarr = await client.post(
            "/api/config/radarr",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "name": "Movies",
                "url": "http://radarr.example/api/v3",
                "api_key": "radarr-key",
                "enabled": True,
                "is_default": True,
            },
        )
        update_general = await client.put(
            "/api/config/general",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "dry_run": False,
                "log_level": "debug",
                "webhook_shared_token": "next-token",
                "http_timeout_seconds": 17,
            },
        )
        created_id = create_radarr.json()["radarr"][0]["id"]
        delete_radarr = await client.delete(
            f"/api/config/radarr/{created_id}",
            headers={"X-Admin-Token": "admin-token"},
        )

    assert initial.status_code == 200
    assert initial.json()["radarr"] == []
    assert create_radarr.status_code == 200
    assert create_radarr.json()["radarr"][0]["name"] == "Movies"
    assert update_general.status_code == 200
    assert update_general.json()["general"]["dry_run"] is False
    assert update_general.json()["general"]["log_level"] == "DEBUG"
    assert delete_radarr.status_code == 204
    assert container.webhook_shared_token == "next-token"

    await container.close()


@pytest.mark.asyncio
async def test_legacy_jellyseerr_config_route_writes_canonical_seerr_payload(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as client:
        response = await client.post(
            "/api/config/jellyseerr",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "name": "Migrated Seerr",
                "url": "https://seerr.example.com",
                "api_key": "key",
            },
        )

    assert response.status_code == 200
    assert "jellyseerr" not in response.json()
    assert response.json()["seerr"][0]["kind"] == "seerr"
    assert "/api/config/seerr" in app.openapi()["paths"]
    assert "/api/config/jellyseerr" not in app.openapi()["paths"]

    await container.close()


@pytest.mark.asyncio
async def test_runtime_config_crud_supports_all_tier_one_downloaders(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)
    headers = {"X-Admin-Token": "admin-token"}

    async with app_client(app) as client:
        qbt = await client.post(
            "/api/config/downloaders/qbittorrent",
            headers=headers,
            json={
                "name": "qBittorrent",
                "url": "http://qbt",
                "api_key": "qbt_test_key",
                "seeding_policy": "defer",
                "min_seed_ratio": 1.5,
            },
        )
        transmission = await client.post(
            "/api/config/downloaders/transmission",
            headers=headers,
            json={"name": "Transmission", "url": "http://transmission"},
        )
        deluge = await client.post(
            "/api/config/downloaders/deluge",
            headers=headers,
            json={"name": "Deluge", "url": "http://deluge", "password": "secret"},
        )
        rtorrent = await client.post(
            "/api/config/downloaders/rtorrent",
            headers=headers,
            json={"name": "rTorrent", "url": "http://rtorrent"},
        )
        rtorrent_id = rtorrent.json()["downloaders"][-1]["id"]
        deleted = await client.delete(
            f"/api/config/downloaders/rtorrent/{rtorrent_id}",
            headers=headers,
        )
        invalid_policy = await client.post(
            "/api/config/downloaders/transmission",
            headers=headers,
            json={"name": "Invalid", "url": "http://invalid", "seeding_policy": "defer"},
        )

    assert qbt.status_code == 200
    assert qbt.json()["downloaders"][0]["seeding_policy"] == "defer"
    assert qbt.json()["downloaders"][0]["min_seed_ratio"] == 1.5
    assert transmission.status_code == 200
    assert deluge.status_code == 200
    assert rtorrent.status_code == 200
    assert [service["kind"] for service in rtorrent.json()["downloaders"]] == [
        "qbittorrent",
        "transmission",
        "deluge",
        "rtorrent",
    ]
    assert deleted.status_code == 204
    assert invalid_policy.status_code == 422
    assert [service.kind.value for service in container.config.downloaders] == [
        "qbittorrent",
        "transmission",
        "deluge",
    ]

    await container.close()


@pytest.mark.asyncio
async def test_first_run_config_does_not_seed_integrations_from_env(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url="http://radarr.example/api/v3",
        radarr_api_key="radarr-key",
        sonarr_url="http://sonarr.example/api/v3",
        sonarr_api_key="sonarr-key",
        seerr_url="http://seerr.example/api/v1",
        seerr_api_key="seerr-key",
        downloader_kind="qbittorrent",
        qbittorrent_url="http://qbt.example",
        qbittorrent_username="user",
        qbittorrent_password="pass",
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as client:
        response = await client.get("/api/config", headers={"X-Admin-Token": "admin-token"})

    assert response.status_code == 200
    assert response.json()["radarr"] == []
    assert response.json()["sonarr"] == []
    assert response.json()["seerr"] == []
    assert response.json()["downloaders"] == []
    assert response.json()["general"]["webhook_shared_token"] == "secret-token"

    await container.close()


@pytest.mark.asyncio
async def test_redacted_config_export_import_endpoint_is_fail_safe(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=False,
        webhook_shared_token="webhook-secret",
        http_timeout_seconds=5.0,
        downloader_kind="qbittorrent",
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)
    headers = {"X-Admin-Token": "admin-token"}

    async with app_client(app) as client:
        exported = await client.get("/api/config/export", headers=headers)
        document = exported.json()
        document["services"].append(
            {
                "id": "imported-radarr",
                "kind": "radarr",
                "name": "Imported Radarr",
                "url": "https://url-user:url-password@radarr.example/api/v3?api_key=query-secret",
                "enabled": True,
                "is_default": True,
            }
        )
        imported = await client.post("/api/config/import", headers=headers, json=document)
        saved = await client.get("/api/config", headers=headers)

    assert exported.status_code == 200
    assert "webhook-secret" not in exported.text
    assert imported.status_code == 200
    assert imported.json()["dry_run"] is True
    assert saved.json()["general"]["dry_run"] is True
    assert saved.json()["general"]["webhook_shared_token"] == "webhook-secret"
    assert saved.json()["radarr"] == [
        {
            "id": "imported-radarr",
            "kind": "radarr",
            "name": "Imported Radarr",
            "url": "https://radarr.example/api/v3",
            "enabled": False,
            "is_default": True,
            "api_key": "",
        }
    ]

    await container.close()


@pytest.mark.asyncio
@respx.mock
async def test_runtime_config_connection_test_returns_structured_failure(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)
    respx.post("http://qbt/api/v2/auth/login").respond(status_code=403, text="Fails.")

    async with app_client(app) as client:
        response = await client.post(
            "/api/config/downloaders/qbittorrent/test",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "name": "qBittorrent",
                "url": "http://qbt",
                "username": "bad-user",
                "password": "bad-pass",
                "enabled": True,
                "is_default": True,
            },
        )

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "rejected the configured credentials" in response.json()["message"]

    await container.close()


@pytest.mark.asyncio
@respx.mock
async def test_sonarr_test_endpoint_normalizes_plain_base_url_to_api_v3(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)
    route = respx.get("https://sonarr.example.com/api/v3/series").respond(status_code=200, json=[])

    async with app_client(app) as client:
        response = await client.post(
            "/api/config/sonarr/test",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "name": "Sonarr",
                "url": "https://sonarr.example.com",
                "api_key": "key",
                "enabled": True,
                "is_default": True,
            },
        )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert route.called

    await container.close()


@pytest.mark.asyncio
@respx.mock
async def test_seerr_test_endpoint_normalizes_plain_base_url_to_api_v1(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token="admin-token",
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)
    route = respx.get("https://seerr.example.com/api/v1/media").respond(
        status_code=200,
        json={"pageInfo": {"results": 0}, "results": []},
    )

    async with app_client(app) as client:
        response = await client.post(
            "/api/config/seerr/test",
            headers={"X-Admin-Token": "admin-token"},
            json={
                "name": "Seerr",
                "url": "https://seerr.example.com",
                "api_key": "key",
                "enabled": True,
                "is_default": True,
            },
        )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert route.called

    await container.close()


@pytest.mark.asyncio
async def test_first_run_admin_registration_enables_session_auth(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token=None,
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as client:
        status_before = await client.get("/api/auth/status")
        register = await client.post(
            "/api/auth/register",
            headers={"Origin": "http://test"},
            json={"username": "admin", "password": "super-secret-123"},
        )
        status_after = await client.get("/api/auth/status")
        config_response = await client.get("/api/config")

    assert status_before.status_code == 200
    assert status_before.json()["requires_registration"] is True
    assert register.status_code == 200
    assert "token" not in register.json()
    assert register.json()["csrf_token"]
    assert "HttpOnly" in register.headers["set-cookie"]
    assert status_after.status_code == 200
    assert status_after.json()["authenticated"] is True
    assert status_after.json()["username"] == "admin"
    assert config_response.status_code == 200

    await container.close()


@pytest.mark.asyncio
async def test_user_roles_are_listed_and_enforced_for_mutations(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "users.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token=None,
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as admin_client:
        register = await admin_client.post(
            "/api/auth/register",
            headers={"Origin": "http://test"},
            json={"username": "admin", "password": "super-secret-123"},
        )
        csrf = register.json()["csrf_token"]
        viewer_session = container.auth_service.create_session_for_user("viewer@example.com")

        listed = await admin_client.get("/api/users")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as viewer_client:
            viewer_client.cookies.set("cleanarr_session", viewer_session.token)
            viewer_dashboard = await viewer_client.get("/api/dashboard")
            viewer_users = await viewer_client.get("/api/users")
            viewer_config = await viewer_client.get("/api/config")
            viewer_mutation = await viewer_client.put(
                "/api/config/general",
                headers={"Origin": "http://test", "X-CSRF-Token": viewer_session.csrf_token},
                json=container.config.general.model_dump(),
            )

        updated = await admin_client.patch(
            "/api/users/viewer%40example.com/role",
            headers={"Origin": "http://test", "X-CSRF-Token": csrf},
            json={"role": "admin"},
        )
        original_admin_demoted = await admin_client.patch(
            "/api/users/admin/role",
            headers={"Origin": "http://test", "X-CSRF-Token": csrf},
            json={"role": "viewer"},
        )

    assert listed.status_code == 200
    assert {user["username"] for user in listed.json()["users"]} == {"admin", "viewer@example.com"}
    assert viewer_dashboard.status_code == 200
    assert viewer_users.status_code == 403
    assert viewer_config.status_code == 403
    assert viewer_mutation.status_code == 403
    assert viewer_mutation.json()["detail"] == "Administrator role required"
    assert updated.status_code == 200 and updated.json()["role"] == "admin"
    assert original_admin_demoted.status_code == 200

    await container.close()


@pytest.mark.asyncio
async def test_cookie_session_requires_same_origin_csrf_for_mutations(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        db_path=str(tmp_path / "cleanarr.db"),
        config_state_path=str(tmp_path / "runtime-config.json"),
        admin_shared_token=None,
        log_level="INFO",
        dry_run=True,
        webhook_shared_token="secret-token",
        http_timeout_seconds=5.0,
        radarr_url=None,
        radarr_api_key=None,
        sonarr_url=None,
        sonarr_api_key=None,
        seerr_url=None,
        seerr_api_key=None,
        downloader_kind="qbittorrent",
        qbittorrent_url=None,
        qbittorrent_username=None,
        qbittorrent_password=None,
    )
    container = ServiceContainer.from_settings(settings)
    app = create_app(container=container)

    async with app_client(app) as client:
        register = await client.post(
            "/api/auth/register",
            headers={"Origin": "http://test"},
            json={"username": "admin", "password": "super-secret-123"},
        )
        csrf_token = register.json()["csrf_token"]
        missing_csrf = await client.post(
            "/api/auth/logout",
            headers={"Origin": "http://test"},
        )
        wrong_origin = await client.post(
            "/api/auth/logout",
            headers={"Origin": "https://attacker.example", "X-CSRF-Token": csrf_token},
        )
        logout = await client.post(
            "/api/auth/logout",
            headers={"Origin": "http://test", "X-CSRF-Token": csrf_token},
        )
        status_after = await client.get("/api/auth/status")

    set_cookie = register.headers["set-cookie"]
    assert "HttpOnly" in set_cookie
    assert "SameSite=strict" in set_cookie
    assert "Max-Age=604800" in set_cookie
    assert missing_csrf.status_code == 403
    assert missing_csrf.json()["detail"] == "Invalid CSRF token"
    assert wrong_origin.status_code == 403
    assert wrong_origin.json()["detail"] == "Same-origin browser request required"
    assert logout.status_code == 204
    assert "cleanarr_session=" in logout.headers["set-cookie"]
    assert "Max-Age=0" in logout.headers["set-cookie"]
    assert status_after.json()["authenticated"] is False
    assert status_after.headers["content-security-policy"].startswith("default-src 'self'")
    assert "style-src 'self' 'unsafe-inline'" in status_after.headers["content-security-policy"]
    assert "script-src 'self'" in status_after.headers["content-security-policy"]
    assert status_after.headers["x-frame-options"] == "DENY"

    await container.close()


@pytest.mark.asyncio
async def test_dashboard_requires_admin_authentication(tmp_path: Path) -> None:
    app = create_app(container=FakeContainer(FakeService(results=[]), db_path=tmp_path / "cleanarr.db"))

    async with app_client(app) as client:
        response = await client.get("/api/dashboard")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_incomplete_episode_webhook_is_safely_ignored(tmp_path: Path) -> None:
    factory = DeletionStrategyFactory(
        dry_run=True,
        logger=logging.getLogger("tests.webhook"),
        radarr=FakeRadarrClient(movies=[], history_by_movie={}),
        sonarr=FakeSonarrClient(series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={}),
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=FakeDownloaderClient(existing_hashes=set()),
    )
    container = FakeContainer(CascadeDeletionService(factory), db_path=tmp_path / "cleanarr.db")
    app = create_app(container=container)
    async with app_client(app) as client:
        response = await client.post(
            "/webhook/jellyfin",
            headers={"X-Webhook-Token": "secret-token"},
            json={
                "notification_type": "ItemDeleted",
                "item_type": "Episode",
                "item_id": "episode",
                "series_id": "series",
                "name": "Folge 7",
                "season_number": None,
                "episode_number": 7,
            },
        )
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    result = response.json()["results"][0]
    assert [action["reason"] for action in result["actions"]] == ["source_scope_incomplete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "file_remains",
        "reappeared",
        "missing_tvdb",
        "ambiguous_tvdb",
        "duplicate_coordinates",
        "different_numbering",
        "wrong_series",
        "range",
    ],
)
@respx.mock(assert_all_called=False)
async def test_issue_63_replays_null_season_webhook_in_dry_run(
    tmp_path: Path, case: str, respx_mock: respx.MockRouter
) -> None:
    payload = {
        "notification_type": "ItemDeleted",
        "item_type": "Episode",
        "item_id": "00000000-0000-0000-0000-000000000107",
        "name": "Folge 7",
        "path": None,
        "tmdb_id": None,
        "tvdb_id": 11229823,
        "imdb_id": "tt37533934",
        "series_name": "Cyberpunk: Edgerunners",
        "series_id": "00000000-0000-0000-0000-000000000105",
        "season_number": None,
        "episode_number": 7,
        "episode_end_number": 8 if case == "range" else None,
        "occurred_at": "12/01/2026 12:00:00",
    }

    def jellyfin_items(request: Request) -> Response:
        if request.url.params["IncludeItemTypes"] == "Series":
            assert request.url.params["Ids"] == payload["series_id"]
            items = [
                {
                    "Id": payload["series_id"],
                    "Name": payload["series_name"],
                    "Type": "Series",
                    "ProviderIds": {"Tvdb": "384541", "Tmdb": "105248", "Imdb": "tt12590266"},
                }
            ]
        elif case == "reappeared" and "Ids" not in request.url.params:
            items = [
                {
                    "Id": "recreated-episode",
                    "Name": payload["name"],
                    "Type": "Episode",
                    "ProviderIds": {"Tvdb": "11229823"},
                }
            ]
        else:
            items = []
        return Response(200, json={"Items": items, "TotalRecordCount": len(items)})

    respx_mock.get("http://jellyfin/Items").mock(side_effect=jellyfin_items)
    sonarr_series = respx_mock.get("http://sonarr/api/v3/series").respond(
        json=[
            {
                "id": 5,
                "title": payload["series_name"],
                "path": "/tv/show",
                "tvdbId": 384541,
                "tmdbId": 105248,
                "imdbId": "tt12590266",
            }
        ]
    )
    target = {
        "id": 207,
        "seriesId": 6 if case == "wrong_series" else 5,
        "tvdbId": 0 if case == "missing_tvdb" else 11229823,
        "seasonNumber": 2,
        "episodeNumber": 17 if case == "different_numbering" else 7,
        "episodeFileId": 500 if case == "file_remains" else 0,
        "hasFile": case == "file_remains",
        "monitored": True,
    }
    other_episode = dict(
        target,
        id=107,
        seriesId=5,
        tvdbId=11229823 if case == "ambiguous_tvdb" else 9876543,
        seasonNumber=2 if case == "duplicate_coordinates" else 1,
        episodeNumber=7,
        episodeFileId=110,
        hasFile=True,
    )
    respx_mock.get("http://sonarr/api/v3/episode", params={"seriesId": 5}).respond(json=[other_episode, target])
    history = respx_mock.get("http://sonarr/api/v3/history/series").respond(json=[])
    seerr = FakeSeerrClient(
        media=[SeerrMedia(3, "tv", 105248, 384541, "tt12590266", None)],
        requests=[SeerrRequest(4, 3, "tv", (2,), False, None, None, None, None, None, ())],
        issues=[SeerrIssue(21, 3, 2, 7), SeerrIssue(11, 3, 1, 7)],
    )
    sonarr = SonarrClient(base_url="http://sonarr/api/v3", api_key="key", timeout_seconds=5)
    jellyfin = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    factory = DeletionStrategyFactory(
        dry_run=True,
        logger=logging.getLogger("tests.webhook"),
        radarr=FakeRadarrClient(movies=[], history_by_movie={}),
        sonarr=sonarr,
        seerr=seerr,
        downloader=NullDownloaderClient(),
    )
    container = FakeContainer(CascadeDeletionService(factory, jellyfin=jellyfin), db_path=tmp_path / "cleanarr.db")
    try:
        async with app_client(create_app(container=container)) as client:
            response = await client.post("/webhook/jellyfin", headers={"X-Webhook-Token": "secret-token"}, json=payload)
    finally:
        await sonarr.close()
        await jellyfin.close()

    assert response.status_code == 200
    actions = response.json()["results"][0]["actions"]
    by_action = {action["action"]: action for action in actions}
    if case == "absent":
        assert by_action["unmonitor_episodes"]["status"] == "dry_run"
        assert by_action["unmonitor_episodes"]["details"]["season_number"] == 2
        assert by_action["unmonitor_episodes"]["details"]["episode_ids"] == [207]
        assert by_action["delete_issue"]["status"] == "dry_run"
        assert by_action["delete_issue"]["details"]["issue_id"] == 21
        assert by_action["retain_request"]["reason"] == "partial_request_retained"
    elif case == "file_remains":
        assert by_action["delete_episode_scope"]["details"]["season_number"] == 2
        assert by_action["delete_hashes"]["reason"] == "missing_download_history"
        assert all(action["status"] == "skipped" for action in actions)
    elif case == "reappeared":
        assert by_action["confirm_deletion"]["reason"] == "source_still_present"
        assert not sonarr_series.called
    elif case == "wrong_series":
        assert by_action["process_event"]["reason"] == "downstream_error"
    else:
        assert by_action["verify_event_scope"]["reason"] == "source_scope_incomplete"
        assert not any(action["status"] == "dry_run" for action in actions)
    assert history.called is (case in {"absent", "file_remains"})
    assert all(call.request.method == "GET" for call in respx_mock.calls)
    assert not seerr.deleted_request_ids and not seerr.deleted_issue_ids
