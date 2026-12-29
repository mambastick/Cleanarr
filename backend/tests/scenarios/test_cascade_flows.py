"""Scenario tests for end-to-end deletion logic."""

from __future__ import annotations

import logging

import pytest

from cleanarr.application.service import CascadeDeletionService
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.domain import (
    ActionStatus,
    DownloaderRemovalResult,
    ItemType,
    JellyfinItem,
    MediaDeletionEvent,
    MediaFingerprint,
    RadarrHistoryRecord,
    RadarrMovie,
    SeerrIssue,
    SeerrMedia,
    SeerrRequest,
    SonarrEpisode,
    SonarrHistoryRecord,
    SonarrSeries,
)
from tests.fakes import (
    FakeDownloaderClient,
    FakeJellyfinLookupClient,
    FakeRadarrClient,
    FakeSeerrClient,
    FakeSonarrClient,
)


def build_service(
    *,
    radarr: FakeRadarrClient | None = None,
    sonarr: FakeSonarrClient | None = None,
    seerr: FakeSeerrClient | None = None,
    downloader: FakeDownloaderClient | None = None,
    jellyfin: FakeJellyfinLookupClient | None = None,
) -> CascadeDeletionService:
    factory = DeletionStrategyFactory(
        dry_run=False,
        logger=logging.getLogger("tests.scenarios"),
        radarr=radarr or FakeRadarrClient(movies=[], history_by_movie={}),
        sonarr=sonarr
        or FakeSonarrClient(series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={}),
        seerr=seerr or FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=downloader or FakeDownloaderClient(existing_hashes=set()),
    )
    return CascadeDeletionService(factory, jellyfin=jellyfin or FakeJellyfinLookupClient())


@pytest.mark.asyncio
async def test_movie_delete_cleans_radarr_seerr_and_downloader() -> None:
    radarr = FakeRadarrClient(
        movies=[RadarrMovie(id=1, title="Movie", path="/data/movie", tmdb_id=100, imdb_id="tt100")],
        history_by_movie={
            1: [
                RadarrHistoryRecord(id=1, movie_id=1, event_type="grabbed", download_id="HASH100", imported_path=None),
            ]
        },
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(id=11, media_type="movie", tmdb_id=100, tvdb_id=None, imdb_id="tt100", jellyfin_media_id=None)
        ],
        requests=[
            SeerrRequest(
                id=21,
                media_id=11,
                media_type="movie",
                season_numbers=(),
                is_4k=False,
                server_id=0,
                profile_id=1,
                root_folder="/data/movie",
                language_profile_id=None,
                requested_by_id=1,
                tags=(),
            )
        ],
        issues=[SeerrIssue(id=31, media_id=11, problem_season=None, problem_episode=None)],
    )
    downloader = FakeDownloaderClient(existing_hashes={"HASH100"})
    service = build_service(radarr=radarr, seerr=seerr, downloader=downloader)

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="movie-1",
            name="Movie",
            fingerprint=MediaFingerprint(tmdb_id=100, imdb_id="tt100"),
        )
    )

    assert result.status.value == "success"
    assert radarr.deleted_movie_ids == [1]
    assert downloader.deleted_hashes == ["HASH100"]
    assert seerr.deleted_request_ids == [21]
    assert seerr.deleted_issue_ids == [31]
    assert seerr.deleted_media_ids == [11]


@pytest.mark.asyncio
async def test_movie_delete_without_arr_history_hash_fails_closed() -> None:
    radarr = FakeRadarrClient(
        movies=[
            RadarrMovie(
                id=1,
                title="Disposable movie",
                path="/test/movie",
                tmdb_id=100,
                imdb_id=None,
                size_on_disk=1024,
                has_file=True,
            )
        ],
        history_by_movie={1: []},
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(
                id=2,
                media_type="movie",
                tmdb_id=100,
                tvdb_id=None,
                imdb_id=None,
                jellyfin_media_id=None,
            )
        ],
        requests=[],
        issues=[],
    )
    service = build_service(radarr=radarr, seerr=seerr)

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.MOVIE,
            item_id="disposable-movie",
            name="Disposable movie",
            fingerprint=MediaFingerprint(tmdb_id=100),
        )
    )

    assert result.status.value == "ignored"
    assert radarr.deleted_movie_ids == []
    assert seerr.deleted_media_ids == []
    assert any(
        action.system == "downloader"
        and action.status is ActionStatus.SKIPPED
        and action.reason is not None
        and action.reason.value == "missing_download_history"
        for action in result.actions
    )


@pytest.mark.asyncio
async def test_series_delete_without_arr_history_hash_fails_closed() -> None:
    sonarr = FakeSonarrClient(
        series=[
            SonarrSeries(
                id=5,
                title="Disposable series",
                path="/test/series",
                tvdb_id=200,
                tmdb_id=300,
                imdb_id=None,
                size_on_disk=2048,
                has_file=True,
            )
        ],
        history_by_series={5: []},
        episodes_by_series={
            5: [
                SonarrEpisode(
                    id=10,
                    series_id=5,
                    season_number=1,
                    episode_number=1,
                    episode_file_id=20,
                    has_file=True,
                    monitored=True,
                )
            ]
        },
        episode_files_by_series={5: []},
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(
                id=3,
                media_type="tv",
                tmdb_id=300,
                tvdb_id=200,
                imdb_id=None,
                jellyfin_media_id=None,
            )
        ],
        requests=[],
        issues=[],
    )
    service = build_service(sonarr=sonarr, seerr=seerr)

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.SERIES,
            item_id="disposable-series",
            name="Disposable series",
            fingerprint=MediaFingerprint(tvdb_id=200, tmdb_id=300),
        )
    )

    assert result.status.value == "ignored"
    assert sonarr.deleted_series_ids == []
    assert seerr.deleted_media_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize("item_type", [ItemType.SEASON, ItemType.EPISODE])
async def test_partial_series_delete_without_arr_history_hash_fails_closed(item_type: ItemType) -> None:
    sonarr = FakeSonarrClient(
        series=[SonarrSeries(id=8, title="Show", path="/test/show", tvdb_id=800, tmdb_id=801, imdb_id=None)],
        history_by_series={8: []},
        episodes_by_series={
            8: [
                SonarrEpisode(
                    id=201,
                    series_id=8,
                    season_number=2,
                    episode_number=1,
                    episode_file_id=402,
                    has_file=True,
                    monitored=True,
                )
            ]
        },
        episode_files_by_series={8: []},
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(
                id=70,
                media_type="tv",
                tmdb_id=801,
                tvdb_id=800,
                imdb_id=None,
                jellyfin_media_id=None,
            )
        ],
        requests=[],
        issues=[SeerrIssue(id=72, media_id=70, problem_season=2, problem_episode=1)],
    )
    service = build_service(
        sonarr=sonarr,
        seerr=seerr,
        jellyfin=FakeJellyfinLookupClient(
            items=[JellyfinItem("series-jf", "Show", "Series", tvdb_id=800, tmdb_id=801)]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=item_type,
            item_id=f"disposable-{item_type.value.lower()}",
            name=f"Disposable {item_type.value}",
            fingerprint=MediaFingerprint(tvdb_id=80001),
            series_id="series-jf",
            season_number=2,
            episode_number=1 if item_type is ItemType.EPISODE else None,
        )
    )

    assert result.status.value == "ignored"
    assert sonarr.unmonitored_episode_ids == []
    assert sonarr.unmonitored_seasons == []
    assert sonarr.deleted_episode_file_ids == []
    assert seerr.deleted_issue_ids == []


@pytest.mark.asyncio
async def test_downloader_failure_keeps_ownership_records_for_safe_retry() -> None:
    class FlakyDownloader:
        attempts = 0

        async def delete_hashes(
            self,
            hashes: list[str],
            *,
            delete_files: bool,
            dry_run: bool = False,
        ) -> list[DownloaderRemovalResult]:
            self.attempts += 1
            if self.attempts == 1:
                return [
                    DownloaderRemovalResult(
                        hash_value=hashes[0],
                        existed=True,
                        client_id="qbt-main",
                        client_kind="qbittorrent",
                        error="qBittorrent temporarily unavailable",
                    )
                ]
            return [
                DownloaderRemovalResult(
                    hash_value=hashes[0],
                    existed=True,
                    client_id="qbt-main",
                    client_kind="qbittorrent",
                )
            ]

    radarr = FakeRadarrClient(
        movies=[RadarrMovie(id=1, title="Movie", path="/data/movie", tmdb_id=100, imdb_id="tt100")],
        history_by_movie={
            1: [
                RadarrHistoryRecord(
                    id=1,
                    movie_id=1,
                    event_type="grabbed",
                    download_id="HASH100",
                    imported_path=None,
                )
            ]
        },
    )
    seerr = FakeSeerrClient(
        media=[
            SeerrMedia(
                id=11,
                media_type="movie",
                tmdb_id=100,
                tvdb_id=None,
                imdb_id="tt100",
                jellyfin_media_id=None,
            )
        ],
        requests=[],
        issues=[],
    )
    downloader = FlakyDownloader()
    factory = DeletionStrategyFactory(
        dry_run=False,
        logger=logging.getLogger("tests.scenarios.retry"),
        radarr=radarr,
        sonarr=FakeSonarrClient(
            series=[],
            history_by_series={},
            episodes_by_series={},
            episode_files_by_series={},
        ),
        seerr=seerr,
        downloader=downloader,
    )
    strategy = factory.for_item_type(ItemType.MOVIE)
    event = MediaDeletionEvent(
        notification_type="ItemDeleted",
        item_type=ItemType.MOVIE,
        item_id="movie-1",
        name="Movie",
        fingerprint=MediaFingerprint(tmdb_id=100, imdb_id="tt100"),
    )

    first = await strategy.handle(event)
    assert first.status.value == "partial_failure"
    assert radarr.deleted_movie_ids == []
    assert seerr.deleted_media_ids == []
    assert any(action.action == "delete_movie" and action.status is ActionStatus.SKIPPED for action in first.actions)

    second = await strategy.handle(event)
    assert second.status.value == "success"
    assert radarr.deleted_movie_ids == [1]
    assert seerr.deleted_media_ids == [11]


@pytest.mark.asyncio
async def test_series_delete_removes_full_series_and_related_requests() -> None:
    sonarr = FakeSonarrClient(
        series=[SonarrSeries(id=5, title="Series", path="/data/series", tvdb_id=200, tmdb_id=300, imdb_id="tt300")],
        history_by_series={
            5: [
                SonarrHistoryRecord(
                    id=1,
                    series_id=5,
                    episode_id=1001,
                    event_type="grabbed",
                    download_id="SERIESA",
                    imported_path=None,
                    release_type=None,
                ),
                SonarrHistoryRecord(
                    id=2,
                    series_id=5,
                    episode_id=1002,
                    event_type="grabbed",
                    download_id="SERIESB",
                    imported_path=None,
                    release_type=None,
                ),
            ]
        },
        episodes_by_series={
            5: [
                SonarrEpisode(
                    id=1001,
                    series_id=5,
                    season_number=1,
                    episode_number=1,
                    episode_file_id=501,
                    has_file=True,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=1002,
                    series_id=5,
                    season_number=1,
                    episode_number=2,
                    episode_file_id=502,
                    has_file=True,
                    monitored=True,
                ),
            ]
        },
        episode_files_by_series={5: []},
    )
    seerr = FakeSeerrClient(
        media=[SeerrMedia(id=50, media_type="tv", tmdb_id=300, tvdb_id=200, imdb_id="tt300", jellyfin_media_id=None)],
        requests=[
            SeerrRequest(
                id=60,
                media_id=50,
                media_type="tv",
                season_numbers=(1,),
                is_4k=False,
                server_id=0,
                profile_id=1,
                root_folder="/data/series",
                language_profile_id=None,
                requested_by_id=1,
                tags=(),
            )
        ],
        issues=[SeerrIssue(id=61, media_id=50, problem_season=1, problem_episode=1)],
    )
    downloader = FakeDownloaderClient(existing_hashes={"SERIESA", "SERIESB"})
    service = build_service(sonarr=sonarr, seerr=seerr, downloader=downloader)

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.SERIES,
            item_id="series-5",
            name="Series",
            fingerprint=MediaFingerprint(tvdb_id=200, tmdb_id=300, imdb_id="tt300"),
        )
    )

    assert result.status.value == "success"
    assert sonarr.deleted_series_ids == [5]
    assert set(downloader.deleted_hashes) == {"SERIESA", "SERIESB"}
    assert seerr.deleted_request_ids == [60]
    assert seerr.deleted_issue_ids == [61]
    assert seerr.deleted_media_ids == [50]


@pytest.mark.asyncio
async def test_season_delete_updates_only_matching_season_request() -> None:
    sonarr = FakeSonarrClient(
        series=[SonarrSeries(id=8, title="Show", path="/data/show", tvdb_id=800, tmdb_id=801, imdb_id=None)],
        history_by_series={
            8: [
                SonarrHistoryRecord(
                    id=1,
                    series_id=8,
                    episode_id=201,
                    event_type="grabbed",
                    download_id="S2HASH1",
                    imported_path=None,
                    release_type=None,
                ),
                SonarrHistoryRecord(
                    id=2,
                    series_id=8,
                    episode_id=202,
                    event_type="grabbed",
                    download_id="S2HASH2",
                    imported_path=None,
                    release_type=None,
                ),
                SonarrHistoryRecord(
                    id=3,
                    series_id=8,
                    episode_id=101,
                    event_type="grabbed",
                    download_id="S1HASH",
                    imported_path=None,
                    release_type=None,
                ),
            ]
        },
        episodes_by_series={
            8: [
                SonarrEpisode(
                    id=101,
                    series_id=8,
                    season_number=1,
                    episode_number=1,
                    episode_file_id=401,
                    has_file=True,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=201,
                    series_id=8,
                    season_number=2,
                    episode_number=1,
                    episode_file_id=402,
                    has_file=True,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=202,
                    series_id=8,
                    season_number=2,
                    episode_number=2,
                    episode_file_id=403,
                    has_file=True,
                    monitored=True,
                ),
            ]
        },
        episode_files_by_series={8: []},
    )
    seerr = FakeSeerrClient(
        media=[SeerrMedia(id=70, media_type="tv", tmdb_id=801, tvdb_id=800, imdb_id=None, jellyfin_media_id=None)],
        requests=[
            SeerrRequest(
                id=71,
                media_id=70,
                media_type="tv",
                season_numbers=(1, 2),
                is_4k=False,
                server_id=0,
                profile_id=1,
                root_folder="/data/show",
                language_profile_id=None,
                requested_by_id=1,
                tags=(),
            )
        ],
        issues=[SeerrIssue(id=72, media_id=70, problem_season=2, problem_episode=1)],
    )
    downloader = FakeDownloaderClient(existing_hashes={"S1HASH", "S2HASH1", "S2HASH2"})
    service = build_service(
        sonarr=sonarr,
        seerr=seerr,
        downloader=downloader,
        jellyfin=FakeJellyfinLookupClient(
            items=[JellyfinItem("series-jf", "Show", "Series", tvdb_id=800, tmdb_id=801)]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.SEASON,
            item_id="season-2",
            name="Season 2",
            fingerprint=MediaFingerprint(tvdb_id=80001),
            series_id="series-jf",
            season_number=2,
        )
    )

    assert result.status.value == "success"
    assert sonarr.unmonitored_episode_ids == [201, 202]
    assert sonarr.unmonitored_seasons == [(8, 2)]
    assert sonarr.deleted_episode_file_ids == [402, 403]
    assert set(downloader.deleted_hashes) == {"S2HASH1", "S2HASH2"}
    assert seerr.updated_requests == {71: [1]}
    assert seerr.deleted_issue_ids == [72]


@pytest.mark.asyncio
async def test_episode_delete_removes_single_safe_file_and_hash() -> None:
    sonarr = FakeSonarrClient(
        series=[SonarrSeries(id=9, title="Show", path="/data/show", tvdb_id=900, tmdb_id=901, imdb_id=None)],
        history_by_series={
            9: [
                SonarrHistoryRecord(
                    id=1,
                    series_id=9,
                    episode_id=301,
                    event_type="grabbed",
                    download_id="EPHASH",
                    imported_path=None,
                    release_type=None,
                ),
            ]
        },
        episodes_by_series={
            9: [
                SonarrEpisode(
                    id=301,
                    series_id=9,
                    season_number=3,
                    episode_number=4,
                    episode_file_id=501,
                    has_file=True,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=302,
                    series_id=9,
                    season_number=3,
                    episode_number=5,
                    episode_file_id=502,
                    has_file=True,
                    monitored=True,
                ),
            ]
        },
        episode_files_by_series={9: []},
    )
    seerr = FakeSeerrClient(
        media=[SeerrMedia(id=90, media_type="tv", tmdb_id=901, tvdb_id=900, imdb_id=None, jellyfin_media_id=None)],
        requests=[
            SeerrRequest(
                id=91,
                media_id=90,
                media_type="tv",
                season_numbers=(3,),
                is_4k=False,
                server_id=0,
                profile_id=1,
                root_folder="/data/show",
                language_profile_id=None,
                requested_by_id=1,
                tags=(),
            )
        ],
        issues=[
            SeerrIssue(id=92, media_id=90, problem_season=3, problem_episode=4),
            SeerrIssue(id=93, media_id=90, problem_season=3, problem_episode=5),
        ],
    )
    service = build_service(
        sonarr=sonarr,
        seerr=seerr,
        downloader=FakeDownloaderClient(existing_hashes={"EPHASH"}),
        jellyfin=FakeJellyfinLookupClient(
            items=[JellyfinItem("series-jf", "Show", "Series", tvdb_id=900, tmdb_id=901)]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.EPISODE,
            item_id="ep-301",
            name="Episode 4",
            fingerprint=MediaFingerprint(tvdb_id=90001),
            series_id="series-jf",
            season_number=3,
            episode_number=4,
        )
    )

    assert result.status.value == "success"
    assert sonarr.unmonitored_episode_ids == [301]
    assert sonarr.deleted_episode_file_ids == [501]
    assert seerr.updated_requests == {}
    assert seerr.deleted_request_ids == []
    assert seerr.deleted_issue_ids == [92]
    assert [issue.id for issue in seerr.issues] == [93]
    retained = next(action for action in result.actions if action.action == "retain_request")
    assert retained.status is ActionStatus.SKIPPED
    assert retained.reason is not None and retained.reason.value == "partial_request_retained"


@pytest.mark.asyncio
async def test_episode_range_updates_seerr_request_only_when_complete_season_is_covered() -> None:
    sonarr = FakeSonarrClient(
        series=[SonarrSeries(id=11, title="Show", path="/data/show", tvdb_id=1100, tmdb_id=1101, imdb_id=None)],
        history_by_series={11: []},
        episodes_by_series={
            11: [
                SonarrEpisode(
                    id=501,
                    series_id=11,
                    season_number=1,
                    episode_number=1,
                    episode_file_id=None,
                    has_file=False,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=502,
                    series_id=11,
                    season_number=1,
                    episode_number=2,
                    episode_file_id=None,
                    has_file=False,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=601,
                    series_id=11,
                    season_number=2,
                    episode_number=1,
                    episode_file_id=None,
                    has_file=False,
                    monitored=True,
                ),
            ]
        },
        episode_files_by_series={11: []},
    )
    seerr = FakeSeerrClient(
        media=[SeerrMedia(id=110, media_type="tv", tmdb_id=1101, tvdb_id=1100, imdb_id=None, jellyfin_media_id=None)],
        requests=[
            SeerrRequest(
                id=111,
                media_id=110,
                media_type="tv",
                season_numbers=(1, 2),
                is_4k=False,
                server_id=0,
                profile_id=1,
                root_folder="/data/show",
                language_profile_id=None,
                requested_by_id=1,
                tags=(),
            )
        ],
        issues=[
            SeerrIssue(id=112, media_id=110, problem_season=1, problem_episode=1),
            SeerrIssue(id=113, media_id=110, problem_season=1, problem_episode=2),
            SeerrIssue(id=114, media_id=110, problem_season=2, problem_episode=1),
        ],
    )
    service = build_service(
        sonarr=sonarr,
        seerr=seerr,
        jellyfin=FakeJellyfinLookupClient(
            items=[JellyfinItem("series-jf", "Show", "Series", tvdb_id=1100, tmdb_id=1101)]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.EPISODE,
            item_id="episode-range",
            name="Episodes 1-2",
            fingerprint=MediaFingerprint(tvdb_id=110001),
            series_id="series-jf",
            season_number=1,
            episode_number=1,
            episode_end_number=2,
        )
    )

    assert result.status.value == "success"
    assert sonarr.unmonitored_episode_ids == [501, 502]
    assert seerr.updated_requests == {111: [2]}
    assert seerr.deleted_issue_ids == [112, 113]
    assert [issue.id for issue in seerr.issues] == [114]


@pytest.mark.asyncio
async def test_episode_delete_logs_pack_and_does_not_remove_hash_or_file() -> None:
    sonarr = FakeSonarrClient(
        series=[
            SonarrSeries(id=10, title="Packed Show", path="/data/packed", tvdb_id=1000, tmdb_id=1001, imdb_id=None)
        ],
        history_by_series={
            10: [
                SonarrHistoryRecord(
                    id=1,
                    series_id=10,
                    episode_id=401,
                    event_type="grabbed",
                    download_id="PACKHASH",
                    imported_path=None,
                    release_type="MultiEpisode",
                ),
                SonarrHistoryRecord(
                    id=2,
                    series_id=10,
                    episode_id=402,
                    event_type="grabbed",
                    download_id="PACKHASH",
                    imported_path=None,
                    release_type="MultiEpisode",
                ),
            ]
        },
        episodes_by_series={
            10: [
                SonarrEpisode(
                    id=401,
                    series_id=10,
                    season_number=1,
                    episode_number=1,
                    episode_file_id=601,
                    has_file=True,
                    monitored=True,
                ),
                SonarrEpisode(
                    id=402,
                    series_id=10,
                    season_number=1,
                    episode_number=2,
                    episode_file_id=602,
                    has_file=True,
                    monitored=True,
                ),
            ]
        },
        episode_files_by_series={10: []},
    )
    downloader = FakeDownloaderClient(existing_hashes={"PACKHASH"})
    service = build_service(
        sonarr=sonarr,
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=downloader,
        jellyfin=FakeJellyfinLookupClient(
            items=[JellyfinItem("series-jf", "Show", "Series", tvdb_id=1000, tmdb_id=1001)]
        ),
    )

    result = await service.process(
        MediaDeletionEvent(
            notification_type="ItemDeleted",
            item_type=ItemType.EPISODE,
            item_id="ep-401",
            name="Episode 1",
            fingerprint=MediaFingerprint(tvdb_id=100001),
            series_id="series-jf",
            season_number=1,
            episode_number=1,
        )
    )

    assert result.status.value == "success"
    assert sonarr.deleted_episode_file_ids == []
    assert downloader.deleted_hashes == []
    assert any(action.reason and action.reason.value == "pack_torrent" for action in result.actions)


@pytest.mark.asyncio
async def test_duplicate_movie_delete_becomes_idempotent_no_match_on_second_run() -> None:
    radarr = FakeRadarrClient(
        movies=[RadarrMovie(id=99, title="Movie", path="/data/movie", tmdb_id=999, imdb_id=None)],
        history_by_movie={
            99: [RadarrHistoryRecord(id=1, movie_id=99, event_type="grabbed", download_id="H999", imported_path=None)]
        },
    )
    service = build_service(
        radarr=radarr,
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=FakeDownloaderClient(existing_hashes={"H999"}),
    )
    event = MediaDeletionEvent(
        notification_type="ItemDeleted",
        item_type=ItemType.MOVIE,
        item_id="movie-99",
        name="Movie",
        fingerprint=MediaFingerprint(tmdb_id=999),
    )

    first_result = await service.process(event)
    second_result = await service.process(event)

    assert first_result.status.value == "success"
    assert second_result.status.value == "ignored"
    assert any(action.reason and action.reason.value == "no_match" for action in second_result.actions)
