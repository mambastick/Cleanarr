"""Tests for the top-level service."""

from dataclasses import dataclass

import pytest

from cleanarr.application.service import CascadeDeletionService
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.domain import (
    ActionStatus,
    DownloaderRemovalResult,
    ExternalServiceError,
    FailureReason,
    ItemType,
    JellyfinItem,
    MediaDeletionEvent,
    MediaFingerprint,
    RadarrHistoryRecord,
    RadarrMovie,
)
from tests.fakes import FakeDownloaderClient, FakeRadarrClient, FakeSeerrClient, FakeSonarrClient


@dataclass
class _FakeJellyfinClient:
    items: list[JellyfinItem]
    error: Exception | None = None

    async def list_items(self, *, include_types: list[str]) -> list[JellyfinItem]:
        if self.error is not None:
            raise self.error
        return [item for item in self.items if item.type in include_types]

    async def find_items(
        self,
        *,
        ids: tuple[str, ...] | list[str] = (),
        provider_ids: tuple[str, ...] | list[str] = (),
        include_types: tuple[str, ...] | list[str] = (),
        accept_language: str | None = None,
    ) -> list[JellyfinItem]:
        if self.error is not None:
            raise self.error
        candidates = [item for item in self.items if not include_types or item.type in include_types]
        if ids:
            return [item for item in candidates if item.id in ids]
        provider_values = set(provider_ids)
        return [
            item
            for item in candidates
            if any(
                value in provider_values
                for value in (
                    f"tvdb.{item.tvdb_id}" if item.tvdb_id is not None else "",
                    f"tmdb.{item.tmdb_id}" if item.tmdb_id is not None else "",
                    f"imdb.{item.imdb_id.casefold()}" if item.imdb_id else "",
                )
            )
        ]


@pytest.mark.asyncio
async def test_service_ignores_non_item_deleted_events() -> None:
    strategy_factory = DeletionStrategyFactory(
        dry_run=False,
        logger=__import__("logging").getLogger("test"),
        radarr=FakeRadarrClient(movies=[], history_by_movie={}),
        sonarr=FakeSonarrClient(series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={}),
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=FakeDownloaderClient(existing_hashes=set()),
    )
    service = CascadeDeletionService(strategy_factory)

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemAdded",
            item_type=ItemType.MOVIE,
            item_id="abc",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=1),
        )
    )

    assert result.status.value == "ignored"
    assert result.actions[0].status == ActionStatus.IGNORED


class _FailingStrategy:
    async def handle(self, event: MediaDeletionEvent):  # type: ignore[no-untyped-def]
        raise ExternalServiceError("seerr", "downstream exploded")


class _FailingStrategyFactory:
    def for_item_type(self, item_type: ItemType) -> _FailingStrategy:
        return _FailingStrategy()


@dataclass
class _PolicyAwareDownloader:
    saw_dry_run: bool = False

    async def delete_hashes(
        self,
        hashes: list[str],
        *,
        delete_files: bool,
        dry_run: bool = False,
    ) -> list[DownloaderRemovalResult]:
        self.saw_dry_run = dry_run
        return [
            DownloaderRemovalResult(
                hash_value=hashes[0],
                existed=True,
                client_kind="transmission",
                skip_reason="Torrent retained by the configured keep policy.",
                seeding_policy="keep",
            )
        ]


@pytest.mark.asyncio
async def test_service_turns_downstream_errors_into_partial_failure() -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(items=[]),
    )  # type: ignore[arg-type]

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="abc",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=1),
        )
    )

    assert result.status.value == "partial_failure"
    assert result.actions[0].status == ActionStatus.FAILED
    assert result.actions[0].reason == FailureReason.DOWNSTREAM_ERROR


@pytest.mark.asyncio
async def test_dry_run_reports_seeding_policy_without_mutating_downloader() -> None:
    downloader = _PolicyAwareDownloader()
    radarr = FakeRadarrClient(
        movies=[RadarrMovie(id=1, title="Movie", path="/movies/movie", tmdb_id=10, imdb_id=None)],
        history_by_movie={
            1: [
                RadarrHistoryRecord(
                    id=2,
                    movie_id=1,
                    event_type="grabbed",
                    download_id="HASH",
                    imported_path="/movies/movie/movie.mkv",
                )
            ]
        },
    )
    strategy_factory = DeletionStrategyFactory(
        dry_run=True,
        logger=__import__("logging").getLogger("test"),
        radarr=radarr,
        sonarr=FakeSonarrClient(series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={}),
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=downloader,  # type: ignore[arg-type]
    )

    result = await CascadeDeletionService(strategy_factory, jellyfin=_FakeJellyfinClient(items=[])).process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="jf-movie",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=10, path="/movies/movie"),
        )
    )

    downloader_action = next(action for action in result.actions if action.system == "transmission")
    assert downloader.saw_dry_run is True
    assert downloader_action.status is ActionStatus.SKIPPED
    assert downloader_action.reason is FailureReason.SEEDING_POLICY
    assert radarr.deleted_movie_ids == []


@pytest.mark.asyncio
async def test_service_blocks_series_cascade_when_item_reappears_after_move() -> None:
    sonarr = FakeSonarrClient(
        series=[],
        history_by_series={},
        episodes_by_series={},
        episode_files_by_series={},
    )
    seerr = FakeSeerrClient(media=[], requests=[], issues=[])
    downloader = FakeDownloaderClient(existing_hashes=set())
    strategy_factory = DeletionStrategyFactory(
        dry_run=False,
        logger=__import__("logging").getLogger("test"),
        radarr=FakeRadarrClient(movies=[], history_by_movie={}),
        sonarr=sonarr,
        seerr=seerr,
        downloader=downloader,
    )
    service = CascadeDeletionService(
        strategy_factory,
        jellyfin=_FakeJellyfinClient(
            items=[
                JellyfinItem(
                    id="new-jellyfin-id",
                    name="Scooby-Doo! Mystery Incorporated",
                    type="Series",
                    tvdb_id=174681,
                    tmdb_id=18123,
                    imdb_id="tt1660055",
                )
            ]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.SERIES,
            item_id="old-jellyfin-id",
            name="Scooby-Doo! Mystery Incorporated",
            fingerprint=MediaFingerprint(
                tvdb_id=174681,
                tmdb_id=18123,
                imdb_id="tt1660055",
                path="/data/media/series/Scooby-Doo! Mystery Incorporated (2010) [tvdbid-174681]",
            ),
        )
    )

    assert result.status.value == "ignored"
    assert result.actions[0].action == "confirm_deletion"
    assert result.actions[0].reason == FailureReason.SOURCE_STILL_PRESENT
    assert sonarr.deleted_series_ids == []
    assert seerr.deleted_request_ids == []
    assert seerr.deleted_media_ids == []
    assert downloader.deleted_hashes == []


@pytest.mark.asyncio
async def test_service_provider_fallback_preserves_case_insensitive_imdb_matching() -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(items=[JellyfinItem(id="new-id", name="Movie", type="Movie", imdb_id="tt123")]),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="old-id",
            name="Movie",
            fingerprint=MediaFingerprint(imdb_id="TT123"),
        )
    )

    assert result.status.value == "ignored"
    assert result.actions[0].reason is FailureReason.SOURCE_STILL_PRESENT


@pytest.mark.asyncio
async def test_service_allows_cascade_when_provider_catalog_has_no_match() -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(items=[JellyfinItem(id="unrelated-id", name="Other", type="Movie", tmdb_id=99)]),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="old-id",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=42),
        )
    )

    assert result.status.value == "partial_failure"
    assert result.actions[0].reason is FailureReason.DOWNSTREAM_ERROR


@pytest.mark.asyncio
async def test_service_fails_closed_when_jellyfin_presence_check_fails() -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(
            items=[],
            error=ExternalServiceError("jellyfin", "temporarily unavailable"),
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="abc",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=1),
        )
    )

    assert result.status.value == "partial_failure"
    assert result.actions[0].action == "confirm_deletion"
    assert result.actions[0].status == ActionStatus.FAILED
    assert result.actions[0].reason == FailureReason.SOURCE_UNVERIFIABLE


@pytest.mark.asyncio
async def test_service_fails_closed_when_jellyfin_is_missing() -> None:
    service = CascadeDeletionService(_FailingStrategyFactory())  # type: ignore[arg-type]

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="abc",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=1),
        )
    )

    assert result.status.value == "partial_failure"
    assert result.actions[0].status is ActionStatus.FAILED
    assert result.actions[0].reason is FailureReason.SOURCE_UNVERIFIABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        [],
        [JellyfinItem(id="parent", name="Show", type="Series")],
        [JellyfinItem(id="parent", name="Show", type="Movie", tvdb_id=20)],
    ],
)
async def test_partial_webhook_never_uses_child_provider_ids_for_downstream_series(
    items: list[JellyfinItem],
) -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(items=items),  # type: ignore[arg-type]
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.SEASON,
            item_id="deleted-season",
            name="Season 2",
            fingerprint=MediaFingerprint(tvdb_id=20),
            series_id="parent",
            season_number=2,
        )
    )

    assert len(result.actions) == 1
    assert result.actions[0].reason is FailureReason.SOURCE_PARENT_UNVERIFIABLE


@pytest.mark.asyncio
async def test_partial_webhook_keeps_child_provider_ids_for_source_absence() -> None:
    service = CascadeDeletionService(
        _FailingStrategyFactory(),  # type: ignore[arg-type]
        jellyfin=_FakeJellyfinClient(
            items=[
                JellyfinItem(id="parent", name="Show", type="Series", tvdb_id=10),
                JellyfinItem(id="restored-episode", name="Episode 1", type="Episode", tvdb_id=20),
            ],
        ),  # type: ignore[arg-type]
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.EPISODE,
            item_id="previous-id",
            name="Episode 1",
            fingerprint=MediaFingerprint(tvdb_id=20),
            series_id="parent",
            season_number=2,
            episode_number=1,
        )
    )

    assert len(result.actions) == 1
    assert result.actions[0].reason is FailureReason.SOURCE_STILL_PRESENT
