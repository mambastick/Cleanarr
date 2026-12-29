"""Check the Sonarr NAS fallback against real files in a disposable fixture."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest

from cleanarr.application.deletion_jobs import nas_ownership_proof
from cleanarr.application.strategies import SeasonDeletionStrategy
from cleanarr.domain import (
    ActionStatus,
    DownloaderContentInventory,
    DownloaderContentScope,
    FailureReason,
    ItemType,
    MediaDeletionEvent,
    MediaFingerprint,
    SonarrEpisode,
    SonarrEpisodeFile,
    SonarrSeries,
)
from cleanarr.infrastructure import nas_ownership
from tests.fakes import FakeDownloaderClient, FakeRadarrClient, FakeSeerrClient, FakeSonarrClient


@pytest.fixture
def season(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "tv"
    folder = root / "Fixture"
    folder.mkdir(parents=True)
    file = folder / "episode.mkv"
    file.write_bytes(b"episode")
    torrent = tmp_path / "torrent.mkv"
    torrent.write_bytes(b"unrelated")
    monkeypatch.setattr(nas_ownership, "_mounts", lambda: (nas_ownership._Mount(tmp_path, "42", "nfs4", True),))
    series = SonarrSeries(id=2, title="Series", path=str(folder), tvdb_id=7, tmdb_id=None, imdb_id=None)
    sonarr = FakeSonarrClient(
        series=[series],
        history_by_series={2: []},
        episodes_by_series={2: [SonarrEpisode(1, 2, 1, 1, 10, True, True)]},
        episode_files_by_series={2: [SonarrEpisodeFile(10, str(file), file.name, 1)]},
    )
    scopes = [DownloaderContentScope("A" * 40, (str(torrent),))]

    async def read():
        return (("qbt", DownloaderContentInventory(tuple(scopes))),)

    verifier = nas_ownership.NasSeasonOwnership(str(root), radarr=FakeRadarrClient([], {}), read_inventories=read)
    event = MediaDeletionEvent(
        "ItemDeleted",
        ItemType.SEASON,
        "manual:sonarr:2:season:1",
        "Series",
        MediaFingerprint(tvdb_id=7, path=str(folder), path_namespace="arr"),
        season_number=1,
    )
    return file, sonarr, scopes, event, verifier


def strategy(sonarr, verifier, *, dry_run: bool) -> SeasonDeletionStrategy:
    return SeasonDeletionStrategy(
        dry_run=dry_run,
        logger=logging.getLogger("tests.nas_season"),
        sonarr=sonarr,
        seerr=FakeSeerrClient(media=[], requests=[], issues=[]),
        downloader=FakeDownloaderClient(existing_hashes=set()),
        nas_ownership=verifier,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hazard", ["another_season", "torrent", "hardlink", "missing_inventory", "sidecar"])
async def test_nas_season_blocks_unsafe_scope(season, hazard: str) -> None:
    file, sonarr, scopes, event, verifier = season
    if hazard == "another_season":
        sonarr.episodes_by_series[2].append(SonarrEpisode(2, 2, 2, 1, 10, True, True))
    elif hazard == "torrent":
        scopes.append(DownloaderContentScope("B" * 40, (str(file),)))
    elif hazard == "hardlink":
        (file.parent / "alias.mkv").hardlink_to(file)
    elif hazard == "missing_inventory":
        scopes.append(DownloaderContentScope("B" * 40, (), uncertain=True))
    else:
        file.with_suffix(".srt").write_bytes(b"Unaccounted Sonarr extra")
    result = await strategy(sonarr, verifier, dry_run=True).handle(event)
    assert any(action.reason is FailureReason.OWNERSHIP_UNVERIFIABLE for action in result.actions)
    assert all(action.status is ActionStatus.SKIPPED for action in result.actions)
    assert not sonarr.deleted_episode_file_ids
    assert file.is_file()


@pytest.mark.asyncio
async def test_nas_season_preview_binds_exact_file_and_rejects_changed_proof(season) -> None:
    file, sonarr, _, event, verifier = season
    preview = await strategy(sonarr, verifier, dry_run=True).handle(event)
    assert [(action.system, action.action) for action in preview.actions] == [
        ("sonarr", "unmonitor_episodes"),
        ("sonarr", "delete_episode_file"),
        ("sonarr", "unmonitor_season"),
        ("seerr", "resolve_media"),
    ]
    assert nas_ownership_proof(preview)
    file.write_bytes(b"changed")
    result = await strategy(sonarr, verifier, dry_run=False).handle(
        replace(event, manual_nas_proof=nas_ownership_proof(preview))
    )
    assert any(action.reason is FailureReason.OWNERSHIP_UNVERIFIABLE for action in result.actions)
    assert not sonarr.deleted_episode_file_ids
    assert not sonarr.unmonitored_episode_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("file_removed", [True, False])
async def test_confirmed_season_cleans_seerr_only_after_confirmed_file_removal(
    season, monkeypatch: pytest.MonkeyPatch, file_removed: bool
) -> None:
    file, sonarr, _, event, verifier = season
    unrelated = file.parent / "unrelated.mkv"
    unrelated.write_bytes(b"unrelated episode in another season")
    sonarr.episode_files_by_series[2].append(SonarrEpisodeFile(11, str(unrelated), unrelated.name, 2))
    sonarr.episodes_by_series[2].append(SonarrEpisode(2, 2, 2, 1, 11, True, True))

    preview = await strategy(sonarr, verifier, dry_run=True).handle(event)
    proof = nas_ownership_proof(preview)
    assert proof is not None

    async def delete(episode_file_id: int) -> None:
        assert episode_file_id == 10
        sonarr.deleted_episode_file_ids.append(episode_file_id)
        if file_removed:
            file.unlink()
            sonarr.episode_files_by_series[2].pop(0)

    async def removal_verified(paths, supplied_proof):
        assert paths == [str(file)]
        assert supplied_proof == proof
        return not file.exists()

    monkeypatch.setattr(sonarr, "delete_episode_file", delete)
    monkeypatch.setattr(verifier, "removal_verified", removal_verified)
    result = await strategy(sonarr, verifier, dry_run=False).handle(replace(event, manual_nas_proof=proof))
    assert sonarr.deleted_episode_file_ids == [10]
    assert unrelated.is_file()
    assert any(action.system == "seerr" for action in result.actions) is file_removed
    assert sonarr.unmonitored_seasons == ([(2, 1)] if file_removed else [])
