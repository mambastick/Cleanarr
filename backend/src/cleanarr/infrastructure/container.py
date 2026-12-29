"""Composition root and mutable runtime container."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from cleanarr.application.authentication import AuthenticationService
from cleanarr.application.configuration import RuntimeConfigurationService
from cleanarr.application.service import CascadeDeletionService
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.application.users import UserAdministrationService
from cleanarr.domain.config import (
    JellyfinServiceConfig,
    RuntimeConfig,
    SeerrServiceConfig,
)
from cleanarr.domain.users import UserAuthSource, UserRole
from cleanarr.infrastructure.auth import InMemorySessionStore, PasswordHasher
from cleanarr.infrastructure.clients import (
    JellyfinServerClient,
    NullDownloaderClient,
    NullJellyfinServerClient,
    NullRadarrClient,
    NullSeerrClient,
    NullSonarrClient,
    RadarrClient,
    SeerrClient,
    SonarrClient,
)
from cleanarr.infrastructure.config_store import SqliteConfigStore
from cleanarr.infrastructure.configuration_connections import ServiceConnectionTester, build_downloader_client
from cleanarr.infrastructure.downloaders import (
    DownloaderTarget,
    MultiDownloaderClient,
)
from cleanarr.infrastructure.logging import configure_logging
from cleanarr.infrastructure.nas_ownership import NasMovieOwnership, NasSeasonOwnership
from cleanarr.infrastructure.retention_repository import SqliteRetentionRepository
from cleanarr.infrastructure.routers import MultiRadarrClient, MultiSonarrClient, RadarrTarget, SonarrTarget
from cleanarr.infrastructure.settings import Settings
from cleanarr.infrastructure.users import SqliteUserAccountStore


@dataclass
class ServiceRuntime:
    """Current live service graph built from saved configuration."""

    config: RuntimeConfig
    service: CascadeDeletionService
    strategy_factory: DeletionStrategyFactory
    radarr: RoutedRadarrClient
    sonarr: RoutedSonarrClient
    seerr: SeerrClient | NullSeerrClient
    downloader: DownloaderClient
    jellyfin_server: JellyfinServerClient | NullJellyfinServerClient
    retention_repository: SqliteRetentionRepository

    async def close(self) -> None:
        """Dispose all HTTP clients."""

        await self.radarr.close()
        await self.sonarr.close()
        await self.seerr.close()
        await self.downloader.close()
        await self.jellyfin_server.close()


class ServiceContainer:
    """Own mutable runtime state plus config CRUD helpers."""

    def __init__(
        self,
        *,
        settings: Settings,
        config_service: RuntimeConfigurationService,
        auth_service: AuthenticationService,
        users_service: UserAdministrationService,
        runtime: ServiceRuntime,
    ) -> None:
        self.settings = settings
        self.config_service = config_service
        self.auth_service = auth_service
        self.users_service = users_service
        self._runtime = runtime
        self._runtime_lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> ServiceContainer:
        config_service = RuntimeConfigurationService(
            store=SqliteConfigStore(
                settings.db_path,
                migrate_from=settings.config_state_path,
            ),
            settings=settings,
            connection_tester=ServiceConnectionTester(),
        )
        user_store = SqliteUserAccountStore(settings.db_path)
        existing_admin = config_service.get_config().admin
        if existing_admin.configured and existing_admin.username:
            user_store.ensure_user(existing_admin.username, UserAuthSource.LOCAL, UserRole.ADMIN)
        auth_service = AuthenticationService(
            config_service=config_service,
            password_hasher=PasswordHasher(),
            session_store=InMemorySessionStore(),
            user_store=user_store,
        )
        users_service = UserAdministrationService(user_store)
        runtime = cls._build_runtime(settings=settings, config=config_service.get_config())
        return cls(
            settings=settings,
            config_service=config_service,
            auth_service=auth_service,
            users_service=users_service,
            runtime=runtime,
        )

    @property
    def config(self) -> RuntimeConfig:
        """Return a snapshot of the live runtime configuration."""

        return self._runtime.config

    @property
    def service(self) -> CascadeDeletionService:
        """Return the current cascade deletion service."""

        return self._runtime.service

    @property
    def radarr(self) -> RoutedRadarrClient:
        return self._runtime.radarr

    @property
    def sonarr(self) -> RoutedSonarrClient:
        return self._runtime.sonarr

    @property
    def seerr(self) -> SeerrClient | NullSeerrClient:
        return self._runtime.seerr

    @property
    def downloader(self) -> DownloaderClient:
        return self._runtime.downloader

    @property
    def jellyfin_server(self) -> JellyfinServerClient | NullJellyfinServerClient:
        return self._runtime.jellyfin_server

    @property
    def retention_repository(self) -> SqliteRetentionRepository:
        return self._runtime.retention_repository

    @property
    def strategy_factory(self) -> DeletionStrategyFactory:
        return self._runtime.strategy_factory

    @property
    def webhook_shared_token(self) -> str | None:
        """Return the currently active webhook token."""

        return self._runtime.config.general.webhook_shared_token

    @property
    def admin_shared_token(self) -> str | None:
        """Return the static admin token used for config mutations."""

        return self.settings.admin_shared_token

    async def refresh_runtime(self) -> None:
        """Rebuild the live service graph from persisted config."""

        async with self._runtime_lock:
            new_runtime = self._build_runtime(settings=self.settings, config=self.config_service.get_config())
            old_runtime = self._runtime
            self._runtime = new_runtime
        await old_runtime.close()

    async def close(self) -> None:
        """Dispose all underlying HTTP clients."""

        await self._runtime.close()

    @staticmethod
    def _build_runtime(*, settings: Settings, config: RuntimeConfig) -> ServiceRuntime:
        logger = logging.getLogger("cleanarr")
        general = config.general
        configure_logging(general.log_level)

        active_radarr = [service for service in config.radarr if service.enabled]
        active_sonarr = [service for service in config.sonarr if service.enabled]
        active_seerr = ServiceContainer._pick_active_seerr(config.seerr)
        active_downloaders = [service for service in config.downloaders if service.enabled]
        active_jellyfin = ServiceContainer._pick_active_jellyfin(config.jellyfin)

        radarr: RoutedRadarrClient = (
            MultiRadarrClient(
                [
                    RadarrTarget(
                        id=service.id,
                        name=service.name,
                        client=RadarrClient(
                            base_url=service.url,
                            api_key=service.api_key,
                            timeout_seconds=general.http_timeout_seconds,
                        ),
                    )
                    for service in active_radarr
                ]
            )
            if active_radarr
            else NullRadarrClient()
        )
        sonarr: RoutedSonarrClient = (
            MultiSonarrClient(
                [
                    SonarrTarget(
                        id=service.id,
                        name=service.name,
                        client=SonarrClient(
                            base_url=service.url,
                            api_key=service.api_key,
                            timeout_seconds=general.http_timeout_seconds,
                        ),
                    )
                    for service in active_sonarr
                ]
            )
            if active_sonarr
            else NullSonarrClient()
        )
        seerr = (
            SeerrClient(
                base_url=active_seerr.url,
                api_key=active_seerr.api_key,
                timeout_seconds=general.http_timeout_seconds,
            )
            if active_seerr
            else NullSeerrClient()
        )
        downloader: DownloaderClient = (
            MultiDownloaderClient(
                [
                    DownloaderTarget(
                        id=service.id,
                        name=service.name,
                        kind=service.kind.value,
                        client=build_downloader_client(
                            service,
                            timeout_seconds=general.http_timeout_seconds,
                        ),
                    )
                    for service in active_downloaders
                ]
            )
            if active_downloaders
            else NullDownloaderClient()
        )
        jellyfin_server = (
            JellyfinServerClient(
                base_url=active_jellyfin.url,
                api_key=active_jellyfin.api_key,
                timeout_seconds=general.http_timeout_seconds,
            )
            if active_jellyfin
            else NullJellyfinServerClient()
        )
        retention_repository = SqliteRetentionRepository(Path(settings.db_path))
        retention_thresholds = {
            service.id: (service.min_seed_ratio, service.min_seed_time_minutes) for service in active_downloaders
        }

        nas_ownership = (
            NasMovieOwnership(
                settings.nas_import_root,
                path_map_file=settings.nas_radarr_path_map_file,
                radarr=radarr,
                sonarr=sonarr,
                read_inventories=downloader.verified_content_inventories,
            )
            if settings.nas_import_root and isinstance(downloader, MultiDownloaderClient)
            else None
        )
        nas_season_ownership = (
            NasSeasonOwnership(
                settings.nas_sonarr_import_root, radarr=radarr, read_inventories=downloader.verified_content_inventories
            )
            if settings.nas_sonarr_import_root and isinstance(downloader, MultiDownloaderClient)
            else None
        )
        strategy_factory = DeletionStrategyFactory(
            dry_run=general.dry_run,
            logger=logger,
            radarr=radarr,
            sonarr=sonarr,
            seerr=seerr,
            downloader=downloader,
            retention=retention_repository,
            retention_thresholds=retention_thresholds,
            nas_ownership=nas_ownership,
            nas_season_ownership=nas_season_ownership,
        )
        return ServiceRuntime(
            config=config,
            service=CascadeDeletionService(strategy_factory, jellyfin=jellyfin_server),
            strategy_factory=strategy_factory,
            radarr=radarr,
            sonarr=sonarr,
            seerr=seerr,
            downloader=downloader,
            jellyfin_server=jellyfin_server,
            retention_repository=retention_repository,
        )

    @staticmethod
    def _pick_active_seerr(
        services: list[SeerrServiceConfig],
    ) -> SeerrServiceConfig | None:
        enabled = [service for service in services if service.enabled]
        if not enabled:
            return None
        default = next((service for service in enabled if service.is_default), None)
        return default or enabled[0]

    @staticmethod
    def _pick_active_jellyfin(
        services: list[JellyfinServiceConfig],
    ) -> JellyfinServiceConfig | None:
        enabled = [service for service in services if service.enabled]
        if not enabled:
            return None
        default = next((service for service in enabled if service.is_default), None)
        return default or enabled[0]


DownloaderClient = MultiDownloaderClient | NullDownloaderClient
RoutedRadarrClient = MultiRadarrClient | NullRadarrClient
RoutedSonarrClient = MultiSonarrClient | NullSonarrClient
