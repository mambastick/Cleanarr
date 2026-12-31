"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, ValidationError
from starlette.middleware.base import RequestResponseEndpoint

from cleanarr.api.auth_schemas import (
    AdminCredentialsRequest,
    AuthSessionResponse,
    AuthStatusResponse,
    SSOLoginResponse,
)
from cleanarr.api.cleanup_candidates import create_cleanup_candidates_router
from cleanarr.api.config_schemas import (
    ConnectionTestResponse,
    DelugeServiceRequest,
    GeneralConfigRequest,
    JellyfinServiceRequest,
    QbittorrentServiceRequest,
    RadarrServiceRequest,
    RTorrentServiceRequest,
    RuntimeConfigResponse,
    SeerrServiceRequest,
    SonarrServiceRequest,
    TransmissionServiceRequest,
)
from cleanarr.api.dashboard import (
    JELLYFIN_GENERIC_TEMPLATE,
    ActivityStore,
    DashboardResponse,
    HealthProbeStore,
    WebhookAttemptStore,
    build_dashboard_response,
)
from cleanarr.api.downloads import create_downloads_router
from cleanarr.api.library_schemas import (
    LibraryDetailResponse,
    LibraryFailureResponse,
    LibraryItemResponse,
    LibraryItemsResponse,
    LibraryMoviesResponse,
    LibrarySeriesResponse,
    ManualDeleteBatchListResponse,
    ManualDeleteBatchPreviewRequest,
    ManualDeleteBatchPreviewResponse,
    ManualDeleteBatchResponse,
    ManualDeleteBatchSubmitRequest,
    ManualDeleteJobListResponse,
    ManualDeleteJobResponse,
    ManualDeletePreviewResponse,
    ManualDeleteRequest,
    MovieSummary,
    SeasonSummary,
    SeriesSummary,
)
from cleanarr.api.operations import (
    ConfigImportResponse,
    RedactedConfigExport,
    SupportBundle,
    build_support_bundle,
    export_redacted_config,
    import_redacted_config,
    render_metrics,
)
from cleanarr.api.schemas import JellyfinWebhookPayload, ProcessingResultResponse, WebhookBatchResponse
from cleanarr.api.storage import StorageResponse
from cleanarr.api.user_schemas import UserAccountListResponse, UserAccountResponse, UserRoleUpdateRequest
from cleanarr.application.authentication import LoginThrottledError
from cleanarr.application.cleanup_candidates import CleanupCandidatesService
from cleanarr.application.deletion_batches import (
    BatchNotFoundError,
    BatchPlanChangedError,
    BatchQueueFullError,
    BatchValidationError,
    ManualDeletionBatchService,
)
from cleanarr.application.deletion_events import DeletionExecutionCoordinator, WebhookInterruptedUnknownError
from cleanarr.application.deletion_jobs import (
    DeletionJobActiveError,
    DeletionJobIdempotencyConflictError,
    DeletionJobIdempotencyRequiredError,
    DeletionJobIdempotencyRetiredError,
    DeletionJobNotFoundError,
    DeletionPreflightError,
    ManualDeletionJobService,
    validate_plan_confirmation,
)
from cleanarr.application.downloads import DownloadsService, NullDownloaderFleet, collect_arr_history_evidence
from cleanarr.application.jellyfin_deletion import correlate_manual_jellyfin_webhook
from cleanarr.application.jellyfin_refresh import bind_manual_refresh
from cleanarr.application.library import (
    LibraryArtworkError,
    LibraryCursorError,
    LibraryItemNotFoundError,
    LibraryService,
    LibraryUnavailableError,
)
from cleanarr.application.manual_deletion import (
    LibraryItemChangedError,
    ManualDeletionNotFoundError,
    ManualDeletionService,
    ManualDeletionValidationError,
)
from cleanarr.application.ports import DownloaderFleetPort
from cleanarr.application.service import CascadeDeletionService
from cleanarr.application.storage import StorageRefreshThrottledError, StorageService
from cleanarr.application.users import LastAdministratorError, UserNotFoundError
from cleanarr.domain import LibraryEnrichment, LibraryItem, MediaDeletionEvent, ProcessingResult, SonarrSeries
from cleanarr.domain.config import BaseServiceConfig, GeneralConfig, ServiceKind
from cleanarr.domain.users import UserRole
from cleanarr.infrastructure.clients import NullJellyfinServerClient, NullRadarrClient, NullSonarrClient
from cleanarr.infrastructure.container import ServiceContainer
from cleanarr.infrastructure.deletion_repository import SQLiteDeletionRepository
from cleanarr.infrastructure.downloads_repository import DownloadsRepository
from cleanarr.infrastructure.nas_ownership import SharedRemovalVerification
from cleanarr.infrastructure.oidc import (
    OIDCError,
    create_pkce_challenge,
    discover_oidc_provider,
    exchange_authorization_code,
    fetch_jwks,
    validate_id_token,
)
from cleanarr.infrastructure.settings import Settings

_logger = logging.getLogger("cleanarr")
_COOKIE_NAME = "cleanarr_session"
_SSO_STATE_COOKIE_NAME = "cleanarr_sso_state"
_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 7
_SSO_STATE_MAX_AGE_SECONDS = 60 * 5
_SSO_ERROR_PREFIX = "/?sso_error="
_HTTP_UNPROCESSABLE_CONTENT = 422


def _library_failure(code: str, *, media_type: str | None = None) -> LibraryFailureResponse:
    """Create a stable, non-sensitive list failure projection."""

    source = {
        "jellyfin_unavailable": "jellyfin",
        "ambiguous_jellyfin_match": "jellyfin",
        "series_detail_unavailable": "sonarr",
        "ambiguous_profile": "routing",
        "catalog_unavailable": {"movie": "radarr", "series": "sonarr"}.get(media_type or "", "arr"),
    }.get(code, "library")
    message = {
        "jellyfin_unavailable": "Jellyfin metadata is temporarily unavailable.",
        "ambiguous_jellyfin_match": "Conflicting Jellyfin provider IDs prevent a safe library match.",
        "series_detail_unavailable": "Series detail is temporarily unavailable.",
        "ambiguous_profile": "The library item could not be assigned to one service profile.",
        "catalog_unavailable": "The Arr library catalogue is temporarily unavailable.",
    }.get(code, "The library read is incomplete.")
    return LibraryFailureResponse(source=source, code=code, message=message)


def _has_active_service(services: Sequence[BaseServiceConfig]) -> bool:
    return any(getattr(s, "enabled", False) for s in services)


def _manual_deletion_transport_error(
    exc: ManualDeletionValidationError | ManualDeletionNotFoundError,
) -> HTTPException:
    """Map application resolution errors to the established HTTP contract."""

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND
        if isinstance(exc, ManualDeletionNotFoundError)
        else _HTTP_UNPROCESSABLE_CONTENT,
        detail=str(exc),
    )


async def _health_probe_loop(container: ServiceContainer, health_store: HealthProbeStore) -> None:
    """Background task: probe all configured downstream services periodically."""

    async def _probe(name: str, configured: bool, client: Any) -> None:
        if not configured:
            health_store.update(name, "unconfigured")
            return
        try:
            await asyncio.wait_for(client.ping(), timeout=10.0)
            version = "unknown"
            get_version = getattr(client, "get_version", None)
            if get_version is not None:
                try:
                    version = str(await asyncio.wait_for(get_version(), timeout=10.0))
                except Exception:  # noqa: BLE001
                    version = "unknown"
            health_store.update(name, "healthy", version=version)
        except Exception as exc:
            _logger.warning("Health probe [%s] failed: %s: %s", name, type(exc).__name__, exc)
            health_store.update(name, "unreachable")

    await asyncio.sleep(5)
    while True:
        config = container.config
        try:
            await asyncio.gather(
                _probe("Radarr", _has_active_service(config.radarr), container.radarr),
                _probe("Sonarr", _has_active_service(config.sonarr), container.sonarr),
                _probe("Seerr", _has_active_service(config.seerr), container.seerr),
                _probe("Downloader", _has_active_service(config.downloaders), container.downloader),
                _probe("Jellyfin", _has_active_service(config.jellyfin), container.jellyfin_server),
            )
        except Exception:
            _logger.exception("Health probe loop encountered an unexpected error")
        await asyncio.sleep(30)


async def _download_policy_loop(container: ServiceContainer, downloads_service: DownloadsService) -> None:
    """Run the opt-in reversible policy with bounded cancellation-aware cadence."""

    await asyncio.sleep(30)
    while True:
        config = container.config
        policy = config.general.seeding_stop_policy
        if policy.enabled:
            downloads_service.set_downloader(container.downloader)
            try:
                history_hashes, history_failed = await collect_arr_history_evidence(
                    radarr=container.radarr,
                    radarr_configured=any(profile.enabled for profile in config.radarr),
                    sonarr=container.sonarr,
                    sonarr_configured=any(profile.enabled for profile in config.sonarr),
                )
                await downloads_service.refresh(
                    config=config.general,
                    arr_history_hashes=history_hashes,
                    arr_source_failed=history_failed,
                )
                await downloads_service.evaluate_and_apply_policy(config=config.general)
            except Exception as exc:  # pragma: no cover - defensive background isolation
                # Keep downstream exception text (which can contain private
                # URLs, paths, or server details) out of application logs.
                _logger.warning("Download policy cycle failed: %s", type(exc).__name__)
            delay = policy.interval_seconds
        else:
            delay = 30
        await asyncio.sleep(max(30, min(delay, 86_400)))


async def _storage_refresh_loop(storage_service: StorageService) -> None:
    """Refresh the in-memory storage sample every minute without blocking startup."""

    while True:
        await asyncio.sleep(60)
        try:
            await storage_service.get()
        except Exception as exc:  # pragma: no cover - defensive background isolation
            _logger.warning("Storage refresh cycle failed: %s", type(exc).__name__)


def _extract_token(authorization: str | None, header_token: str | None) -> str | None:
    if header_token:
        return header_token
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:]
    return None


def _cookie_secure(request: Request) -> bool:
    secure_override = getattr(request.app.state.container.settings, "session_cookie_secure", None)
    return request.url.scheme == "https" if secure_override is None else bool(secure_override)


def _set_session_cookie(response: Response, request: Request, token: str | None) -> None:
    secure = _cookie_secure(request)
    if token:
        response.set_cookie(
            key=_COOKIE_NAME,
            value=token,
            httponly=True,
            max_age=_COOKIE_MAX_AGE_SECONDS,
            samesite="strict",
            secure=secure,
            path="/",
        )
    else:
        response.delete_cookie(
            _COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="strict",
            secure=secure,
        )


def _set_sso_state_cookie(response: Response, request: Request, state: str | None) -> None:
    secure = _cookie_secure(request)
    if state:
        response.set_cookie(
            key=_SSO_STATE_COOKIE_NAME,
            value=state,
            httponly=True,
            max_age=_SSO_STATE_MAX_AGE_SECONDS,
            samesite="lax",
            secure=secure,
            path="/api/auth/sso/callback",
        )
    else:
        response.delete_cookie(
            _SSO_STATE_COOKIE_NAME,
            path="/api/auth/sso/callback",
            httponly=True,
            samesite="lax",
            secure=secure,
        )


def _sso_redirect_uri(request: Request, general: GeneralConfig) -> str:
    if general.sso_redirect_uri:
        return general.sso_redirect_uri
    return str(request.url_for("sso_callback"))


def _sso_error_target(message: str) -> str:
    return f"{_SSO_ERROR_PREFIX}{quote(message)}"


def _sso_redirect_response(request: Request, target: str) -> RedirectResponse:
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    _set_sso_state_cookie(response, request, None)
    response.headers["Cache-Control"] = "no-store"
    return response


def _constant_time_equal(expected: str, provided: str) -> bool:
    return secrets.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def _is_same_origin_browser_request(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    parsed = urlsplit(source)
    expected_host = request.headers.get("host", "").casefold()
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.netloc)
        and parsed.netloc.casefold() == expected_host
        and not parsed.username
        and not parsed.password
    )


def _require_same_origin_browser_request(request: Request) -> None:
    if not _is_same_origin_browser_request(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Same-origin browser request required",
        )


async def require_webhook_token(
    request: Request,
    authorization: str | None = Header(default=None),
    x_webhook_token: str | None = Header(default=None),
) -> None:
    """Validate the shared webhook token when configured."""

    expected = request.app.state.container.webhook_shared_token
    if not expected:
        return
    provided = _extract_token(authorization, x_webhook_token)
    if provided is None or not _constant_time_equal(expected, provided):
        request.app.state.webhook_attempt_store.record(
            outcome="rejected_auth",
            http_status=status.HTTP_401_UNAUTHORIZED,
            message="Webhook token did not match the token saved in CleanArr runtime settings.",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook token",
        )


async def require_admin_token(
    request: Request,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
    x_csrf_token: str | None = Header(default=None),
    cleanarr_session: str | None = Cookie(default=None, alias=_COOKIE_NAME),
) -> None:
    """Validate authenticated access and enforce the persisted user role."""

    container = request.app.state.container
    header_token = _extract_token(authorization, x_admin_token)
    if header_token:
        if container.auth_service.resolve_session(header_token):
            resolve_role = getattr(container.auth_service, "resolve_user_role", None)
            role = resolve_role(header_token) if resolve_role else UserRole.ADMIN
            _require_request_role(request, role)
            return
        expected = container.admin_shared_token
        if expected and _constant_time_equal(expected, header_token):
            return
    elif cleanarr_session and container.auth_service.resolve_session(cleanarr_session):
        resolve_role = getattr(container.auth_service, "resolve_user_role", None)
        role = resolve_role(cleanarr_session) if resolve_role else UserRole.ADMIN
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            _require_same_origin_browser_request(request)
            if not container.auth_service.verify_csrf_token(cleanarr_session, x_csrf_token):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Invalid CSRF token",
                )
        _require_request_role(request, role)
        return

    if not container.config.admin.configured:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin registration required",
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid admin session",
    )


_VIEWER_READ_PATHS = {
    "/api/dashboard",
    "/api/storage/volumes",
}
_VIEWER_READ_PREFIXES = (
    "/api/library/",
    "/api/downloads",
    "/api/actions/delete/jobs",
    "/api/actions/delete/batches",
)


def _require_request_role(request: Request, role: UserRole | None) -> None:
    """Allow viewers only the bounded read projections used by their workspace."""

    if role is UserRole.ADMIN:
        return
    if request.method == "POST" and request.url.path == "/api/auth/logout":
        return
    if request.method == "GET" and (
        request.url.path in _VIEWER_READ_PATHS
        or any(request.url.path.startswith(prefix) for prefix in _VIEWER_READ_PREFIXES)
    ):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator role required")


class SetupWebhookRequest(BaseModel):
    webhook_url: str


class SetupWebhookResponse(BaseModel):
    found: bool
    configured: bool
    message: str


def create_app(*, container: ServiceContainer | None = None) -> FastAPI:
    """Create the FastAPI application."""

    own_container = container is None
    resolved_container = container or ServiceContainer.from_settings(Settings())
    settings = resolved_container.settings
    activity_store = ActivityStore(
        Path(settings.db_path),
        retention_days=resolved_container.config.general.activity_retention_days,
    )
    webhook_attempt_store = WebhookAttemptStore()
    health_probe_store = HealthProbeStore()
    deletion_repository = SQLiteDeletionRepository(Path(settings.db_path))
    execution_coordinator = DeletionExecutionCoordinator(deletion_repository)
    downloads_service = DownloadsService(
        repository=DownloadsRepository(Path(settings.db_path)),
        downloader=cast(DownloaderFleetPort, getattr(resolved_container, "downloader", NullDownloaderFleet())),
        execution_lock=execution_coordinator.lock,
        retention=getattr(resolved_container, "retention_repository", None),
    )
    cleanup_candidates_service = CleanupCandidatesService(
        playback=getattr(resolved_container, "jellyfin_server", NullJellyfinServerClient()),
        radarr=getattr(resolved_container, "radarr", NullRadarrClient()),
        sonarr=getattr(resolved_container, "sonarr", NullSonarrClient()),
        downloads_repository=downloads_service.repository,
    )
    cleanup_candidate_fallbacks = (NullJellyfinServerClient(), NullRadarrClient(), NullSonarrClient())

    async def enrich_library_item(item: LibraryItem) -> LibraryEnrichment:
        """Capture the current runtime graph for detail-only enrichment."""

        request_service = cleanup_candidates_service.with_sources(
            playback=getattr(resolved_container, "jellyfin_server", cleanup_candidate_fallbacks[0]),
            radarr=getattr(resolved_container, "radarr", cleanup_candidate_fallbacks[1]),
            sonarr=getattr(resolved_container, "sonarr", cleanup_candidate_fallbacks[2]),
        )
        return await request_service.enrich_library_item(
            item,
            accept_language=resolved_container.config.general.jellyfin_language,
            config=resolved_container.config.general,
        )

    static_dir = Path(__file__).resolve().parents[1] / "ui" / "static"

    manual_deletion_service = ManualDeletionService(
        radarr=lambda: resolved_container.radarr,
        sonarr=lambda: resolved_container.sonarr,
        jellyfin=lambda: resolved_container.jellyfin_server,
        strategy_factory=lambda: resolved_container.strategy_factory,
        is_dry_run=lambda: resolved_container.config.general.dry_run,
        activity_recorder=activity_store,
        config=lambda: resolved_container.config,
        refresh_storage=(
            SharedRemovalVerification(settings.jellyfin_refresh_shared_root)
            if settings.jellyfin_refresh_shared_root
            else None
        ),
    )
    deletion_jobs = ManualDeletionJobService(
        manual_deletion_service.resolve,
        manual_deletion_service.preview,
        manual_deletion_service.execute,
        repository=deletion_repository,
        execution_lock=execution_coordinator.lock,
    )
    deletion_batches = ManualDeletionBatchService(
        manual_deletion_service.resolve,
        manual_deletion_service.preview,
        manual_deletion_service.execute,
        repository=deletion_repository,
        execution_lock=execution_coordinator.lock,
    )
    library_service = LibraryService(
        config=lambda: resolved_container.config,
        radarr=lambda: getattr(resolved_container, "radarr", NullRadarrClient()),
        sonarr=lambda: getattr(resolved_container, "sonarr", NullSonarrClient()),
        jellyfin=lambda: getattr(resolved_container, "jellyfin_server", NullJellyfinServerClient()),
        detail_enricher=enrich_library_item,
    )
    storage_service = StorageService(
        config=lambda: resolved_container.config,
        radarr=lambda: getattr(resolved_container, "radarr", NullRadarrClient()),
        sonarr=lambda: getattr(resolved_container, "sonarr", NullSonarrClient()),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        await execution_coordinator.initialize()
        await activity_store.initialize()
        app.state.container = resolved_container
        app.state.activity_store = activity_store
        app.state.webhook_attempt_store = webhook_attempt_store
        app.state.health_probe_store = health_probe_store
        app.state.deletion_jobs = deletion_jobs
        app.state.deletion_batches = deletion_batches
        app.state.execution_coordinator = execution_coordinator
        app.state.downloads_service = downloads_service
        app.state.cleanup_candidates_service = cleanup_candidates_service
        app.state.cleanup_candidate_fallbacks = cleanup_candidate_fallbacks
        app.state.library_service = library_service
        app.state.storage_service = storage_service
        downloads_service.repository.recover_running_actions()
        await deletion_jobs.start()
        await deletion_batches.start()
        probe_task = asyncio.create_task(_health_probe_loop(resolved_container, health_probe_store))
        policy_task = asyncio.create_task(_download_policy_loop(resolved_container, downloads_service))
        storage_task = asyncio.create_task(_storage_refresh_loop(storage_service))
        try:
            yield
        finally:
            probe_task.cancel()
            policy_task.cancel()
            storage_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await probe_task
            with contextlib.suppress(asyncio.CancelledError):
                await policy_task
            with contextlib.suppress(asyncio.CancelledError):
                await storage_task
            await deletion_jobs.stop()
            await deletion_batches.stop()
            if own_container:
                await resolved_container.close()

    app = FastAPI(title="CleanArr", version="2.1.3", lifespan=lifespan)
    app.state.container = resolved_container
    app.state.activity_store = activity_store
    app.state.webhook_attempt_store = webhook_attempt_store
    app.state.health_probe_store = health_probe_store
    app.state.deletion_jobs = deletion_jobs
    app.state.deletion_batches = deletion_batches
    app.state.execution_coordinator = execution_coordinator
    app.state.downloads_service = downloads_service
    app.state.cleanup_candidates_service = cleanup_candidates_service
    app.state.cleanup_candidate_fallbacks = cleanup_candidate_fallbacks
    app.state.library_service = library_service
    app.state.storage_service = storage_service
    app.include_router(create_downloads_router())
    app.include_router(create_cleanup_candidates_router())

    @app.middleware("http")
    async def security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
            "object-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
            "img-src 'self' data:; connect-src 'self'",
        )
        if request.url.path.startswith("/api/auth/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready() -> dict[str, str]:
        return {"status": "ready"}

    @app.get(
        "/api/dashboard",
        response_model=DashboardResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def dashboard(request: Request) -> DashboardResponse:
        return await build_dashboard_response(
            config=request.app.state.container.config,
            downloader_kind=request.app.state.container.settings.downloader_kind,
            version=app.version,
            activity_store=request.app.state.activity_store,
            webhook_attempt_store=request.app.state.webhook_attempt_store,
            health_probe_store=request.app.state.health_probe_store,
        )

    @app.get("/api/auth/status", response_model=AuthStatusResponse)
    async def auth_status(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
        cleanarr_session: str | None = Cookie(default=None, alias=_COOKIE_NAME),
    ) -> AuthStatusResponse:
        token = _extract_token(authorization, x_admin_token) or cleanarr_session
        container = request.app.state.container
        status_payload = container.auth_service.get_status(token)
        return AuthStatusResponse.from_domain(
            status_payload,
            ui_language=container.config.general.ui_language,
        )

    @app.get("/api/auth/sso/start", response_model=SSOLoginResponse)
    async def sso_start(request: Request, response: Response) -> SSOLoginResponse:
        container = request.app.state.container
        general = container.config.general
        if not container.auth_service.is_sso_auth_enabled(
            general,
        ) or not container.auth_service.is_sso_configured(general):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="SSO is not configured yet.",
            )

        try:
            metadata = await discover_oidc_provider(general.sso_issuer_url)
        except OIDCError as exc:
            _logger.exception("Failed to fetch OIDC discovery for %s", general.sso_issuer_url)
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail="Could not fetch OpenID discovery data.",
            ) from exc

        state, authorization = container.auth_service.create_sso_state()
        params = {
            "response_type": "code",
            "client_id": general.sso_client_id,
            "redirect_uri": _sso_redirect_uri(request, general),
            "scope": general.sso_scopes,
            "state": state,
            "nonce": authorization.nonce,
            "code_challenge": create_pkce_challenge(authorization.code_verifier),
            "code_challenge_method": "S256",
        }
        authorize_url = f"{metadata.authorization_endpoint}?{urlencode(params)}"
        _set_sso_state_cookie(response, request, state)
        response.headers["Cache-Control"] = "no-store"
        return SSOLoginResponse(authorize_url=authorize_url)

    @app.get("/api/auth/sso/callback", name="sso_callback")
    async def sso_callback(
        request: Request,
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
        cleanarr_sso_state: str | None = Cookie(default=None, alias=_SSO_STATE_COOKIE_NAME),
    ) -> Response:
        if not state or not cleanarr_sso_state or not _constant_time_equal(state, cleanarr_sso_state):
            return _sso_redirect_response(request, _sso_error_target("Invalid or expired SSO browser state."))

        authorization = request.app.state.container.auth_service.consume_sso_state(state)
        if authorization is None:
            return _sso_redirect_response(request, _sso_error_target("Invalid or expired SSO state."))

        if error:
            return _sso_redirect_response(request, _sso_error_target("Identity provider denied authentication."))

        container = request.app.state.container
        general = container.config.general
        if not container.auth_service.is_sso_auth_enabled(
            general,
        ) or not container.auth_service.is_sso_configured(general):
            return _sso_redirect_response(request, _sso_error_target("SSO is not configured."))

        if not code:
            return _sso_redirect_response(request, _sso_error_target("Missing authorization code from provider."))

        try:
            metadata = await discover_oidc_provider(general.sso_issuer_url)
            token_payload = await exchange_authorization_code(
                metadata,
                code=code,
                client_id=general.sso_client_id,
                client_secret=general.sso_client_secret,
                redirect_uri=_sso_redirect_uri(request, general),
                code_verifier=authorization.code_verifier,
            )
            jwks = await fetch_jwks(metadata)
            id_payload = validate_id_token(
                token_payload.get("id_token"),
                jwks=jwks,
                metadata=metadata,
                client_id=general.sso_client_id,
                expected_nonce=authorization.nonce,
            )
            username = container.auth_service.authorize_sso_identity(general, id_payload)
        except (OIDCError, PermissionError) as exc:
            _logger.warning("SSO callback rejected: %s", exc)
            return _sso_redirect_response(
                request,
                _sso_error_target("SSO token validation or access policy failed."),
            )

        session = container.auth_service.create_session_for_user(username)
        redirect_response = RedirectResponse(
            url="/",
            status_code=status.HTTP_303_SEE_OTHER,
        )
        _set_session_cookie(redirect_response, request, session.token)
        _set_sso_state_cookie(redirect_response, request, None)
        redirect_response.headers["Cache-Control"] = "no-store"
        return redirect_response

    @app.post("/api/auth/register", response_model=AuthSessionResponse)
    async def register_admin(
        request: Request,
        response: Response,
        payload: AdminCredentialsRequest,
    ) -> AuthSessionResponse:
        _require_same_origin_browser_request(request)
        try:
            session = request.app.state.container.auth_service.register_admin(
                username=payload.username,
                password=payload.password,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        _set_session_cookie(response, request, session.token)
        response.headers["Cache-Control"] = "no-store"
        return AuthSessionResponse.from_domain(session)

    @app.post("/api/auth/login", response_model=AuthSessionResponse)
    async def login_admin(
        request: Request,
        response: Response,
        payload: AdminCredentialsRequest,
    ) -> AuthSessionResponse:
        _require_same_origin_browser_request(request)
        try:
            session = request.app.state.container.auth_service.login(
                username=payload.username,
                password=payload.password,
                source=request.client.host if request.client else "unknown",
            )
        except LoginThrottledError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from exc
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from exc
        _set_session_cookie(response, request, session.token)
        response.headers["Cache-Control"] = "no-store"
        return AuthSessionResponse.from_domain(session)

    @app.post(
        "/api/auth/logout",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def logout_admin(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
        cleanarr_session: str | None = Cookie(default=None, alias=_COOKIE_NAME),
    ) -> Response:
        token = _extract_token(authorization, x_admin_token) or cleanarr_session
        request.app.state.container.auth_service.logout(token)
        logout_response = Response(status_code=status.HTTP_204_NO_CONTENT)
        _set_session_cookie(logout_response, request, None)
        return logout_response

    @app.get(
        "/api/users",
        response_model=UserAccountListResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def list_users(request: Request) -> UserAccountListResponse:
        """List identities that have authenticated with this CleanArr instance."""

        accounts = request.app.state.container.users_service.list_users()
        return UserAccountListResponse(users=[UserAccountResponse.from_domain(account) for account in accounts])

    @app.patch(
        "/api/users/{username}/role",
        response_model=UserAccountResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_user_role(
        request: Request,
        username: str,
        payload: UserRoleUpdateRequest,
    ) -> UserAccountResponse:
        """Change one role while preserving at least one administrator."""

        try:
            account = request.app.state.container.users_service.update_role(username, payload.role)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except LastAdministratorError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        return UserAccountResponse.from_domain(account)

    @app.get(
        "/api/config",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def get_runtime_config(request: Request) -> RuntimeConfigResponse:
        container = request.app.state.container
        return RuntimeConfigResponse.from_config(
            container.config,
            admin_token_configured=bool(container.admin_shared_token),
        )

    @app.get(
        "/api/config/export",
        response_model=RedactedConfigExport,
        dependencies=[Depends(require_admin_token)],
    )
    async def export_runtime_config(request: Request) -> RedactedConfigExport:
        return export_redacted_config(request.app.state.container.config)

    @app.post(
        "/api/config/import",
        response_model=ConfigImportResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def import_runtime_config(
        request: Request,
        payload: RedactedConfigExport,
    ) -> ConfigImportResponse:
        container = request.app.state.container
        config, result = import_redacted_config(container.config, payload)
        container.config_service.replace_config(config)
        request.app.state.activity_store.set_retention_days(config.general.activity_retention_days)
        await container.refresh_runtime()
        return result

    @app.get(
        "/metrics",
        response_class=PlainTextResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def metrics(request: Request) -> PlainTextResponse:
        payload = await render_metrics(
            version=app.version,
            config=request.app.state.container.config,
            activity_store=request.app.state.activity_store,
            webhook_attempt_store=request.app.state.webhook_attempt_store,
            health_probe_store=request.app.state.health_probe_store,
            deletion_jobs=request.app.state.deletion_jobs,
            downloads_repository=request.app.state.downloads_service.repository,
        )
        return PlainTextResponse(
            payload,
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get(
        "/api/support/bundle",
        response_model=SupportBundle,
        dependencies=[Depends(require_admin_token)],
    )
    async def support_bundle(request: Request) -> SupportBundle:
        return await build_support_bundle(
            version=app.version,
            config=request.app.state.container.config,
            activity_store=request.app.state.activity_store,
            webhook_attempt_store=request.app.state.webhook_attempt_store,
            health_probe_store=request.app.state.health_probe_store,
            deletion_jobs=request.app.state.deletion_jobs,
            downloads_repository=request.app.state.downloads_service.repository,
        )

    @app.get(
        "/api/storage/volumes",
        response_model=StorageResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def storage_volumes(request: Request) -> StorageResponse:
        """Return the cached or newly collected storage read model."""

        snapshot = await request.app.state.storage_service.get()
        general = request.app.state.container.config.general
        return StorageResponse.from_snapshot(
            snapshot,
            warning_free_percent=general.storage_warning_free_percent,
            critical_free_percent=general.storage_critical_free_percent,
        )

    @app.post(
        "/api/storage/refresh",
        response_model=StorageResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def refresh_storage(request: Request) -> StorageResponse:
        """Force one coalesced storage refresh within the manual throttle."""

        try:
            snapshot = await request.app.state.storage_service.refresh()
        except StorageRefreshThrottledError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": exc.code, "message": "Storage refresh is temporarily throttled."},
            ) from exc
        general = request.app.state.container.config.general
        return StorageResponse.from_snapshot(
            snapshot,
            warning_free_percent=general.storage_warning_free_percent,
            critical_free_percent=general.storage_critical_free_percent,
        )

    @app.get(
        "/api/library/items",
        response_model=LibraryItemsResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def library_items(
        request: Request,
        media_type: Literal["movie", "series"] = Query(default="movie"),
        q: str = Query(default="", max_length=256),
        sort: Literal["added", "title", "size"] = Query(default="added"),
        direction: Literal["asc", "desc"] = Query(default="desc"),
        limit: int = Query(default=50, ge=1, le=50),
        cursor: str | None = Query(default=None, max_length=512),
        refresh: bool = Query(default=False),
    ) -> LibraryItemsResponse:
        try:
            page = await request.app.state.library_service.list_items(
                media_type=media_type,
                query=q,
                sort=sort,
                direction=direction,
                limit=limit,
                cursor=cursor,
                refresh=refresh,
            )
        except LibraryCursorError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        return LibraryItemsResponse(
            items=[LibraryItemResponse.from_domain(item, catalog_revision=page.revision) for item in page.items],
            next_cursor=page.next_cursor,
            source_status=page.state.value,
            source_failures=([_library_failure(page.error_code, media_type=media_type)] if page.error_code else []),
            catalog_revision=page.revision,
        )

    @app.get(
        "/api/library/items/{resource_id}",
        response_model=LibraryDetailResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def library_item_detail(
        request: Request,
        resource_id: str,
        refresh: bool = Query(default=False),
    ) -> LibraryDetailResponse:
        try:
            detail = await request.app.state.library_service.get_item(resource_id, refresh=refresh)
        except LibraryItemNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": exc.code, "message": "Library item not found."},
            ) from exc
        except LibraryUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": exc.code, "message": "Library data is temporarily unavailable."},
            ) from exc
        return LibraryDetailResponse.from_domain(detail)

    @app.get(
        "/api/library/artwork/{resource_id}",
        dependencies=[Depends(require_admin_token)],
    )
    async def library_artwork(
        request: Request,
        resource_id: str,
        refresh: bool = Query(default=False),
    ) -> Response:
        try:
            artwork = await request.app.state.library_service.artwork(resource_id, refresh=refresh)
        except LibraryItemNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": exc.code, "message": "Library item not found."},
            ) from exc
        except LibraryUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": exc.code, "message": "Library data is temporarily unavailable."},
            ) from exc
        except LibraryArtworkError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": exc.code, "message": "Artwork is unavailable."},
            ) from exc
        return Response(
            content=artwork.content,
            media_type=artwork.media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.put(
        "/api/config/general",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def put_general_config(
        request: Request,
        payload: GeneralConfigRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.update_general(payload.to_domain())
        request.app.state.activity_store.set_retention_days(payload.activity_retention_days)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(
            config,
            admin_token_configured=bool(container.admin_shared_token),
        )

    @app.post(
        "/api/config/radarr",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_radarr(request: Request, payload: RadarrServiceRequest) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.add_service(payload.to_domain().kind, payload.to_domain())
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/radarr/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_radarr(
        request: Request,
        service_id: str,
        payload: RadarrServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.update_service(
            payload.to_domain(service_id=service_id).kind,
            service_id,
            payload.to_domain(service_id=service_id),
        )
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/radarr/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_radarr(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.RADARR, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/radarr/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_radarr(payload: RadarrServiceRequest, request: Request) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/sonarr",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_sonarr(request: Request, payload: SonarrServiceRequest) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.add_service(payload.to_domain().kind, payload.to_domain())
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/sonarr/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_sonarr(
        request: Request,
        service_id: str,
        payload: SonarrServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.update_service(
            payload.to_domain(service_id=service_id).kind,
            service_id,
            payload.to_domain(service_id=service_id),
        )
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/sonarr/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_sonarr(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.SONARR, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/sonarr/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_sonarr(payload: SonarrServiceRequest, request: Request) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/jellyseerr",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
        include_in_schema=False,
    )
    @app.post(
        "/api/config/seerr",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_seerr(
        request: Request,
        payload: SeerrServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.add_service(payload.to_domain().kind, payload.to_domain())
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/jellyseerr/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
        include_in_schema=False,
    )
    @app.put(
        "/api/config/seerr/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_seerr(
        request: Request,
        service_id: str,
        payload: SeerrServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.update_service(
            payload.to_domain(service_id=service_id).kind,
            service_id,
            payload.to_domain(service_id=service_id),
        )
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/jellyseerr/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
        include_in_schema=False,
    )
    @app.delete(
        "/api/config/seerr/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_seerr(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.SEERR, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/jellyseerr/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
        include_in_schema=False,
    )
    @app.post(
        "/api/config/seerr/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_seerr(
        payload: SeerrServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/downloaders/qbittorrent",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_qbittorrent(
        request: Request,
        payload: QbittorrentServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain()
        config = container.config_service.add_service(service.kind, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/downloaders/qbittorrent/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_qbittorrent(
        request: Request,
        service_id: str,
        payload: QbittorrentServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain(service_id=service_id)
        config = container.config_service.update_service(service.kind, service_id, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/downloaders/qbittorrent/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_qbittorrent(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.QBITTORRENT, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/downloaders/qbittorrent/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_qbittorrent(
        payload: QbittorrentServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/downloaders/transmission",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_transmission(
        request: Request,
        payload: TransmissionServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain()
        config = container.config_service.add_service(service.kind, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/downloaders/transmission/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_transmission(
        request: Request,
        service_id: str,
        payload: TransmissionServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain(service_id=service_id)
        config = container.config_service.update_service(service.kind, service_id, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/downloaders/transmission/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_transmission(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.TRANSMISSION, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/downloaders/transmission/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_transmission(
        payload: TransmissionServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/downloaders/deluge",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_deluge(
        request: Request,
        payload: DelugeServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain()
        config = container.config_service.add_service(service.kind, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/downloaders/deluge/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_deluge(
        request: Request,
        service_id: str,
        payload: DelugeServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain(service_id=service_id)
        config = container.config_service.update_service(service.kind, service_id, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/downloaders/deluge/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_deluge(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.DELUGE, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/downloaders/deluge/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_deluge(
        payload: DelugeServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/downloaders/rtorrent",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_rtorrent(
        request: Request,
        payload: RTorrentServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain()
        config = container.config_service.add_service(service.kind, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/downloaders/rtorrent/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_rtorrent(
        request: Request,
        service_id: str,
        payload: RTorrentServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        service = payload.to_domain(service_id=service_id)
        config = container.config_service.update_service(service.kind, service_id, service)
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/downloaders/rtorrent/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_rtorrent(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.RTORRENT, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/downloaders/rtorrent/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_rtorrent(
        payload: RTorrentServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/jellyfin",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def create_jellyfin(
        request: Request,
        payload: JellyfinServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.add_service(payload.to_domain().kind, payload.to_domain())
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.put(
        "/api/config/jellyfin/{service_id}",
        response_model=RuntimeConfigResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def update_jellyfin(
        request: Request,
        service_id: str,
        payload: JellyfinServiceRequest,
    ) -> RuntimeConfigResponse:
        container = request.app.state.container
        config = container.config_service.update_service(
            payload.to_domain(service_id=service_id).kind,
            service_id,
            payload.to_domain(service_id=service_id),
        )
        await container.refresh_runtime()
        return RuntimeConfigResponse.from_config(config, admin_token_configured=bool(container.admin_shared_token))

    @app.delete(
        "/api/config/jellyfin/{service_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def delete_jellyfin(request: Request, service_id: str) -> Response:
        container = request.app.state.container
        container.config_service.delete_service(ServiceKind.JELLYFIN, service_id)
        await container.refresh_runtime()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/config/jellyfin/test",
        response_model=ConnectionTestResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def test_jellyfin(
        payload: JellyfinServiceRequest,
        request: Request,
    ) -> ConnectionTestResponse:
        result = await request.app.state.container.config_service.test_service(payload.to_domain())
        return ConnectionTestResponse.from_domain(result)

    @app.post(
        "/api/config/jellyfin/setup-webhook",
        response_model=SetupWebhookResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def setup_jellyfin_webhook(
        request: Request,
        payload: SetupWebhookRequest,
    ) -> SetupWebhookResponse:
        container = request.app.state.container
        result = await container.jellyfin_server.setup_webhook(
            webhook_url=payload.webhook_url,
            webhook_token=container.config.general.webhook_shared_token,
            template=JELLYFIN_GENERIC_TEMPLATE,
        )
        return SetupWebhookResponse(**result)

    @app.post(
        "/webhook/jellyfin",
        response_model=WebhookBatchResponse,
        dependencies=[Depends(require_webhook_token)],
    )
    async def webhook_jellyfin(request: Request) -> WebhookBatchResponse:
        try:
            payload = await request.json()
        except ValueError as exc:
            request.app.state.webhook_attempt_store.record(
                outcome="invalid_payload",
                http_status=_HTTP_UNPROCESSABLE_CONTENT,
                message="Request body is not valid JSON.",
            )
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail="Invalid JSON payload",
            ) from exc

        payload_list = payload if isinstance(payload, list) else [payload]
        if not payload_list:
            request.app.state.webhook_attempt_store.record(
                outcome="invalid_payload",
                http_status=_HTTP_UNPROCESSABLE_CONTENT,
                message="Payload array is empty. Jellyfin must send at least one event.",
            )
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail="Empty Jellyfin webhook payload",
            )

        try:
            webhook_payloads = [JellyfinWebhookPayload.model_validate(item) for item in payload_list]
        except ValidationError as exc:
            first_error = exc.errors()[0] if exc.errors() else None
            error_location = " -> ".join(str(part) for part in first_error["loc"]) if first_error is not None else ""
            error_message = first_error["msg"] if first_error is not None else "Payload validation failed."
            request.app.state.webhook_attempt_store.record(
                outcome="invalid_payload",
                http_status=_HTTP_UNPROCESSABLE_CONTENT,
                message=f"{error_location}: {error_message}" if error_location else error_message,
            )
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail="Invalid Jellyfin webhook payload",
            ) from exc

        service = cast(CascadeDeletionService, request.app.state.container.service)

        async def process_and_record(event: MediaDeletionEvent) -> ProcessingResult:
            echo = await correlate_manual_jellyfin_webhook(event, activity_store.recent_results)
            if echo is not None:
                return echo
            result = await service.process(event)
            await request.app.state.activity_store.record(result)
            return result

        results: list[ProcessingResult] = []
        duplicate_count = 0
        try:
            for item in webhook_payloads:
                result, duplicate = await execution_coordinator.process_webhook(
                    item.to_domain(),
                    process_and_record,
                )
                results.append(result)
                if duplicate:
                    duplicate_count += 1
        except WebhookInterruptedUnknownError as exc:
            request.app.state.webhook_attempt_store.record(
                outcome=exc.code,
                http_status=status.HTTP_409_CONFLICT,
                message="A prior webhook delivery has an unknown downstream outcome; automatic replay is blocked.",
                payload_event_count=len(payload_list),
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        batch_response = WebhookBatchResponse.from_results(results)
        first_payload = webhook_payloads[0]
        request.app.state.webhook_attempt_store.record(
            outcome="processed",
            http_status=status.HTTP_200_OK,
            message=(
                f"Processed {len(results)} Jellyfin event(s); suppressed {duplicate_count} completed duplicate(s). "
                f"Overall status: {batch_response.status}."
            ),
            payload_event_count=len(payload_list),
            notification_type=first_payload.notification_type,
            item_type=first_payload.item_type,
            item_name=first_payload.name if len(results) == 1 else f"{len(results)} events",
            result_status=batch_response.status,
        )
        return batch_response

    @app.get(
        "/api/library/series",
        response_model=LibrarySeriesResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def library_series(request: Request) -> LibrarySeriesResponse:
        container = request.app.state.container
        sonarr = container.sonarr
        jellyfin = container.jellyfin_server

        series_list = list(await sonarr.list_series())

        # Fetch Jellyfin series + seasons in a single call for cross-referencing
        accept_language = request.app.state.container.config.general.jellyfin_language
        jf_series_items = list(
            await jellyfin.list_items(
                include_types=["Series", "Season"],
                accept_language=accept_language,
            ),
        )
        jf_series_by_tvdb: dict[int, tuple[str, str]] = {}
        jf_series_by_tmdb: dict[int, tuple[str, str]] = {}
        jf_series_by_imdb: dict[str, tuple[str, str]] = {}
        # parent_id -> season_number -> (jellyfin_id, jellyfin_title)
        jf_seasons_by_parent: dict[str, dict[int, tuple[str, str]]] = {}

        for item in jf_series_items:
            if item.type == "Series":
                if item.tvdb_id:
                    jf_series_by_tvdb[item.tvdb_id] = (item.id, item.name)
                if item.tmdb_id:
                    jf_series_by_tmdb[item.tmdb_id] = (item.id, item.name)
                if item.imdb_id:
                    jf_series_by_imdb[item.imdb_id] = (item.id, item.name)
            elif item.type == "Season" and item.parent_id and item.season_number is not None:
                jf_seasons_by_parent.setdefault(item.parent_id, {})[item.season_number] = (
                    item.id,
                    item.name,
                )

        try:
            seerr_media_items = list(await container.seerr.list_media())
            seerr_requests = list(await container.seerr.list_requests())
        except Exception:  # noqa: BLE001
            _logger.warning(
                "Unable to load Seerr requests for the series library",
                exc_info=True,
            )
            seerr_media_items = []
            seerr_requests = []

        seerr_series_by_tvdb: dict[int, int] = {}
        seerr_series_by_tmdb: dict[int, int] = {}
        seerr_series_by_imdb: dict[str, int] = {}
        for item in seerr_media_items:
            if item.media_type.lower() not in {"tv", "series"}:
                continue
            if item.tvdb_id is not None:
                seerr_series_by_tvdb[item.tvdb_id] = item.id
            if item.tmdb_id is not None:
                seerr_series_by_tmdb[item.tmdb_id] = item.id
            if item.imdb_id is not None:
                seerr_series_by_imdb[item.imdb_id] = item.id
        requested_media_ids: set[int] = set()
        requested_seasons_by_media_id: dict[int, set[int]] = {}
        whole_series_request_ids: set[int] = set()
        for seerr_request in seerr_requests:
            requested_media_ids.add(seerr_request.media_id)
            if seerr_request.season_numbers:
                requested_seasons_by_media_id.setdefault(
                    seerr_request.media_id,
                    set(),
                ).update(seerr_request.season_numbers)
            else:
                whole_series_request_ids.add(seerr_request.media_id)

        def find_jf_series(series: SonarrSeries) -> tuple[str | None, str | None]:
            if series.tvdb_id and series.tvdb_id in jf_series_by_tvdb:
                return jf_series_by_tvdb[series.tvdb_id]
            if series.tmdb_id and series.tmdb_id in jf_series_by_tmdb:
                return jf_series_by_tmdb[series.tmdb_id]
            if series.imdb_id and series.imdb_id in jf_series_by_imdb:
                return jf_series_by_imdb[series.imdb_id]
            return None, None

        def find_seerr_series_id(series: SonarrSeries) -> int | None:
            if series.tvdb_id is not None:
                match = seerr_series_by_tvdb.get(series.tvdb_id)
                if match is not None:
                    return match
            if series.tmdb_id is not None:
                match = seerr_series_by_tmdb.get(series.tmdb_id)
                if match is not None:
                    return match
            if series.imdb_id is not None:
                match = seerr_series_by_imdb.get(series.imdb_id)
                if match is not None:
                    return match
            return None

        result: list[SeriesSummary] = []
        for series in sorted(series_list, key=lambda s: s.title.lower()):
            episodes = list(await sonarr.list_episodes(series.id))
            episode_files = list(await sonarr.list_episode_files(series.id))

            size_by_season: dict[int, int] = {}
            file_count_by_season: dict[int, int] = {}
            for ef in episode_files:
                sn = ef.season_number or 0
                size_by_season[sn] = size_by_season.get(sn, 0) + (ef.size or 0)
                file_count_by_season[sn] = file_count_by_season.get(sn, 0) + 1

            episode_count_by_season: dict[int, int] = {}
            for ep in episodes:
                sn = ep.season_number
                episode_count_by_season[sn] = episode_count_by_season.get(sn, 0) + 1

            season_numbers = sorted({ep.season_number for ep in episodes if ep.season_number > 0})

            jf_series_id, jf_series_title = find_jf_series(series)
            jf_season_map = jf_seasons_by_parent.get(jf_series_id, {}) if jf_series_id else {}
            seerr_media_id = find_seerr_series_id(series)
            has_series_request = seerr_media_id is not None and seerr_media_id in requested_media_ids

            seasons = [
                SeasonSummary(
                    season_number=sn,
                    episode_count=episode_count_by_season.get(sn, 0),
                    episode_file_count=file_count_by_season.get(sn, 0),
                    size_bytes=size_by_season.get(sn, 0),
                    jellyfin_season_id=jf_season_map.get(sn, (None, None))[0],
                    jellyfin_title=jf_season_map.get(sn, (None, None))[1],
                    has_seerr_request=(
                        seerr_media_id is not None
                        and has_series_request
                        and (
                            seerr_media_id in whole_series_request_ids
                            or sn
                            in requested_seasons_by_media_id.get(
                                seerr_media_id,
                                set(),
                            )
                        )
                    ),
                )
                for sn in season_numbers
            ]
            result.append(
                SeriesSummary(
                    sonarr_id=series.id,
                    title=series.title,
                    jellyfin_series_title=jf_series_title,
                    seasons=seasons,
                    jellyfin_series_id=jf_series_id,
                    has_seerr_request=has_series_request,
                )
            )
        return LibrarySeriesResponse(series=result)

    @app.get(
        "/api/library/movies",
        response_model=LibraryMoviesResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def library_movies(request: Request) -> LibraryMoviesResponse:
        container = request.app.state.container
        radarr = container.radarr
        jellyfin = container.jellyfin_server

        movies_list = list(await radarr.list_movies())

        # Fetch Jellyfin movies for cross-referencing
        accept_language = request.app.state.container.config.general.jellyfin_language
        jf_movie_items = list(
            await jellyfin.list_items(include_types=["Movie"], accept_language=accept_language),
        )
        jf_movies_by_tmdb: dict[int, tuple[str, str]] = {}
        jf_movies_by_imdb: dict[str, tuple[str, str]] = {}
        for item in jf_movie_items:
            if item.tmdb_id:
                jf_movies_by_tmdb[item.tmdb_id] = (item.id, item.name)
            if item.imdb_id:
                jf_movies_by_imdb[item.imdb_id] = (item.id, item.name)

        try:
            seerr_media_items = list(await container.seerr.list_media())
            seerr_requests = list(await container.seerr.list_requests())
        except Exception:  # noqa: BLE001
            _logger.warning(
                "Unable to load Seerr requests for the movie library",
                exc_info=True,
            )
            seerr_media_items = []
            seerr_requests = []

        seerr_movies_by_tmdb = {
            item.tmdb_id: item.id for item in seerr_media_items if item.media_type.lower() == "movie" and item.tmdb_id
        }
        seerr_movies_by_imdb = {
            item.imdb_id: item.id for item in seerr_media_items if item.media_type.lower() == "movie" and item.imdb_id
        }
        requested_movie_ids = {item.media_id for item in seerr_requests}

        result: list[MovieSummary] = []
        for movie in sorted(movies_list, key=lambda m: m.title.lower()):
            jf_movie_id: str | None = None
            jellyfin_movie_title: str | None = None
            if movie.tmdb_id and movie.tmdb_id in jf_movies_by_tmdb:
                jf_movie_id, jellyfin_movie_title = jf_movies_by_tmdb[movie.tmdb_id]
            elif movie.imdb_id and movie.imdb_id in jf_movies_by_imdb:
                jf_movie_id, jellyfin_movie_title = jf_movies_by_imdb[movie.imdb_id]
            seerr_media_id: int | None = None
            if movie.tmdb_id and movie.tmdb_id in seerr_movies_by_tmdb:
                seerr_media_id = seerr_movies_by_tmdb[movie.tmdb_id]
            elif movie.imdb_id and movie.imdb_id in seerr_movies_by_imdb:
                seerr_media_id = seerr_movies_by_imdb[movie.imdb_id]
            result.append(
                MovieSummary(
                    radarr_id=movie.id,
                    title=movie.title,
                    jellyfin_movie_title=jellyfin_movie_title,
                    size_bytes=movie.size_on_disk or 0,
                    has_file=bool(movie.has_file),
                    jellyfin_movie_id=jf_movie_id,
                    has_seerr_request=(seerr_media_id is not None and seerr_media_id in requested_movie_ids),
                )
            )
        return LibraryMoviesResponse(movies=result)

    @app.post(
        "/api/actions/delete/preview",
        response_model=ManualDeletePreviewResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def preview_manual_deletion(
        payload: ManualDeleteRequest,
    ) -> ManualDeletePreviewResponse:
        try:
            return await deletion_jobs.preview(payload)
        except LibraryItemChangedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except (ManualDeletionValidationError, ManualDeletionNotFoundError) as exc:
            raise _manual_deletion_transport_error(exc) from exc

    @app.post(
        "/api/actions/delete/jobs",
        response_model=ManualDeleteJobResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin_token)],
    )
    async def queue_manual_delete(
        payload: ManualDeleteRequest,
    ) -> ManualDeleteJobResponse:
        try:
            return await deletion_jobs.submit(payload)
        except LibraryItemChangedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except (ManualDeletionValidationError, ManualDeletionNotFoundError) as exc:
            raise _manual_deletion_transport_error(exc) from exc
        except DeletionPreflightError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except DeletionJobIdempotencyRequiredError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "idempotency_key_required", "message": str(exc)},
            ) from exc
        except DeletionJobIdempotencyConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "idempotency_key_conflict", "message": str(exc)},
            ) from exc
        except DeletionJobIdempotencyRetiredError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "idempotency_key_retired", "message": str(exc)},
            ) from exc

    @app.get(
        "/api/actions/delete/jobs",
        response_model=ManualDeleteJobListResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def list_manual_delete_jobs() -> ManualDeleteJobListResponse:
        return ManualDeleteJobListResponse(jobs=deletion_jobs.list_jobs())

    @app.get(
        "/api/actions/delete/jobs/{job_id}",
        response_model=ManualDeleteJobResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def get_manual_delete_job(job_id: UUID) -> ManualDeleteJobResponse:
        try:
            return deletion_jobs.get(job_id)
        except DeletionJobNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "job_not_found", "message": "Deletion job not found."},
            ) from exc

    @app.delete(
        "/api/actions/delete/jobs/{job_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_admin_token)],
    )
    async def dismiss_manual_delete_job(job_id: UUID) -> Response:
        try:
            await deletion_jobs.dismiss(job_id)
        except DeletionJobNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "job_not_found", "message": "Deletion job not found."},
            ) from exc
        except DeletionJobActiveError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "active_job", "message": "An active deletion job cannot be dismissed."},
            ) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/actions/delete/batches/preview",
        response_model=ManualDeleteBatchPreviewResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def preview_manual_delete_batch(
        payload: ManualDeleteBatchPreviewRequest,
    ) -> ManualDeleteBatchPreviewResponse:
        try:
            return await deletion_batches.preview(payload.children)
        except BatchValidationError as exc:
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    @app.post(
        "/api/actions/delete/batches",
        response_model=ManualDeleteBatchResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin_token)],
    )
    async def queue_manual_delete_batch(
        payload: ManualDeleteBatchSubmitRequest,
    ) -> ManualDeleteBatchResponse:
        try:
            return await deletion_batches.submit(payload)
        except BatchValidationError as exc:
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except BatchPlanChangedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except DeletionJobIdempotencyConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "idempotency_key_conflict", "message": str(exc)},
            ) from exc
        except DeletionJobIdempotencyRetiredError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "idempotency_key_retired", "message": str(exc)},
            ) from exc
        except BatchQueueFullError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "batch_queue_full", "message": str(exc)},
            ) from exc

    @app.get(
        "/api/actions/delete/batches",
        response_model=ManualDeleteBatchListResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def list_manual_delete_batches(
        limit: int = Query(default=20, ge=1, le=50),
        before: UUID | None = None,
    ) -> ManualDeleteBatchListResponse:
        try:
            return deletion_batches.list(limit=limit, before=before)
        except BatchValidationError as exc:
            raise HTTPException(
                status_code=_HTTP_UNPROCESSABLE_CONTENT,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    @app.get(
        "/api/actions/delete/batches/{batch_id}",
        response_model=ManualDeleteBatchResponse,
        dependencies=[Depends(require_admin_token)],
    )
    async def get_manual_delete_batch(batch_id: UUID) -> ManualDeleteBatchResponse:
        try:
            return deletion_batches.get(batch_id)
        except BatchNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "batch_not_found", "message": "Deletion batch not found."},
            ) from exc

    @app.post(
        "/api/actions/delete",
        response_model=ProcessingResultResponse,
        dependencies=[Depends(require_admin_token)],
        include_in_schema=False,
    )
    async def manual_delete(payload: ManualDeleteRequest) -> ProcessingResultResponse:
        async with execution_coordinator.lock:
            try:
                event = await manual_deletion_service.resolve(payload)
                plan = await manual_deletion_service.preview(payload, event)
                validate_plan_confirmation(payload, plan)
            except DeletionPreflightError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": exc.code, "message": str(exc)},
                ) from exc
            except LibraryItemChangedError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": exc.code, "message": str(exc)},
                ) from exc
            except (ManualDeletionValidationError, ManualDeletionNotFoundError) as exc:
                raise _manual_deletion_transport_error(exc) from exc
            return await manual_deletion_service.execute(payload, bind_manual_refresh(event, plan))

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str) -> FileResponse:
        if full_path.startswith(("api/", "health/", "webhook/")):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        index_path = static_dir / "index.html"
        if not index_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Frontend build not found",
            )

        if full_path:
            requested_path = (static_dir / full_path).resolve()
            if requested_path.is_relative_to(static_dir.resolve()) and requested_path.is_file():
                return FileResponse(requested_path)

        return FileResponse(index_path, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    return app
