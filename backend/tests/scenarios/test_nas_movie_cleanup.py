"""Verify physical NAS proof and its use by hash-bound manual deletion jobs."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from cleanarr.api.dashboard import ActivityStore
from cleanarr.application.deletion_jobs import ManualDeletionJobService
from cleanarr.application.deletion_models import ManualDeleteJobStatus, ManualDeleteRequest
from cleanarr.application.manual_deletion import ManualDeletionService
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.domain import (
    DownloaderContentInventory,
    DownloaderContentScope,
    FailureReason,
    ItemType,
    RadarrHistoryRecord,
    RadarrMovie,
    SeerrMedia,
)
from cleanarr.infrastructure import nas_ownership
from cleanarr.infrastructure.deletion_repository import SQLiteDeletionRepository
from tests.fakes import FakeDownloaderClient, FakeRadarrClient, FakeSeerrClient, FakeSonarrClient


class _Radarr(FakeRadarrClient):
    remove_files = True
    local_folder: Path | None = None

    async def list_movie_file_paths(self, movie_id: int) -> tuple[str, ...]:
        movie = next(movie for movie in self.movies if movie.id == movie_id)
        return (str(Path(movie.path) / "movie.mkv"),)

    async def delete_movie(self, movie_id: int, *, delete_files: bool, add_import_exclusion: bool) -> None:
        movie = next(movie for movie in self.movies if movie.id == movie_id)
        if self.remove_files and delete_files:
            shutil.rmtree(self.local_folder or movie.path)
        await super().delete_movie(movie_id, delete_files=delete_files, add_import_exclusion=add_import_exclusion)


@pytest.fixture
def nas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    layout = getattr(request, "param", "shared")
    mapped = layout != "shared"
    volume = tmp_path / "volume"
    root = volume / "movies"
    folder = root / "Legacy" / "Movie"
    folder.mkdir(parents=True)
    media = folder / "movie.mkv"
    media.write_bytes(b"media")
    download = volume / "downloads" / "torrent.mkv"
    download.parent.mkdir()
    download.write_bytes(b"torrent")
    mount = nas_ownership._Mount(volume, "42", "nfs4", True)
    monkeypatch.setattr(nas_ownership, "_mounts", lambda: (mount,))
    movie_path = "/films/Legacy/Movie" if mapped else str(folder)
    movie = RadarrMovie(1, "Movie", movie_path, 42, None, service_id="radarr")
    import_record = RadarrHistoryRecord(1, 1, "downloadFolderImported", None, f"{movie_path}/movie.mkv")
    radarr = _Radarr(movies=[movie], history_by_movie={1: [import_record]})
    radarr.local_folder = folder
    sonarr = FakeSonarrClient(series=[], history_by_series={}, episodes_by_series={}, episode_files_by_series={})
    seerr = FakeSeerrClient(media=[SeerrMedia(7, "movie", 42, None, None, None)], requests=[], issues=[])
    downloader = FakeDownloaderClient(existing_hashes=set())
    torrent_path = "/data/torrent.mkv" if mapped else str(download)
    inventories = [("qbt", DownloaderContentInventory((DownloaderContentScope("A" * 40, (torrent_path,)),)))]
    path_map = None
    if mapped:
        path_map = tmp_path / "path-map.json"
        path_map.write_text(
            json.dumps(
                {
                    "version": 1,
                    "radarr": {"radarr": {"/films": str(root)}},
                    "downloaders": {"qbt": {"/data": str(download.parent)}} if layout == "mapped" else {},
                }
            )
        )

    async def inventory():
        return tuple(inventories)

    proof = nas_ownership.NasMovieOwnership(
        str(root),
        radarr=radarr,
        sonarr=sonarr,
        read_inventories=inventory,
        path_map_file=str(path_map) if path_map else None,
    )
    factory = DeletionStrategyFactory(
        dry_run=False,
        logger=logging.getLogger("nas-test"),
        radarr=radarr,
        sonarr=sonarr,
        seerr=seerr,
        downloader=downloader,
        nas_ownership=proof,
    )
    manual = ManualDeletionService(
        radarr=lambda: radarr,
        sonarr=lambda: sonarr,
        jellyfin=lambda: None,  # type: ignore[arg-type]
        strategy_factory=lambda: factory,
        is_dry_run=lambda: False,
        activity_recorder=ActivityStore(tmp_path / "jobs.db"),
    )
    return media, download, inventories, radarr, seerr, downloader, manual


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hazard", ["torrent", "parent_scope", "hardlink", "alias", "inode_alias", "sidecar", "missing_client"]
)
async def test_nas_preview_fails_closed_for_unverified_storage(
    nas,
    hazard: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media, download, inventories, radarr, seerr, _, manual = nas
    if hazard == "torrent":
        inventories.append(("other", DownloaderContentInventory((DownloaderContentScope("B" * 40, (str(media),)),))))
    elif hazard == "parent_scope":
        inventories.append(
            ("other", DownloaderContentInventory((DownloaderContentScope("B" * 40, (str(media.parent.parent),)),)))
        )
    elif hazard == "hardlink":
        download.unlink()
        download.hardlink_to(media)
    elif hazard == "alias":
        download.unlink()
        download.symlink_to(media)
    elif hazard == "inode_alias":
        original_stat = nas_ownership._stat_on_mount

        def alias_stat(path: Path, mount, device):
            return original_stat(media if path == download else path, mount, device)

        monkeypatch.setattr(nas_ownership, "_stat_on_mount", alias_stat)
    elif hazard == "sidecar":
        media.with_suffix(".unknown").write_bytes(b"unregistered data")
    else:
        inventories.clear()

    request = ManualDeleteRequest(item_type=ItemType.MOVIE, radarr_movie_id=1)
    result = await manual.preview(request, await manual.resolve(request))

    assert any(action.reason is FailureReason.OWNERSHIP_UNVERIFIABLE for action in result.actions)
    assert media.is_file()
    assert radarr.deleted_movie_ids == []
    assert seerr.deleted_media_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize("nas", ["shared", "mapped"], indirect=True)
@pytest.mark.parametrize(("remove_files", "has_seerr"), [(True, True), (True, False), (False, True)])
async def test_confirmed_nas_job_only_cleans_seerr_after_the_folder_disappears(
    tmp_path: Path, nas, remove_files: bool, has_seerr: bool
) -> None:
    media, download, _, radarr, seerr, downloader, manual = nas
    radarr.remove_files = remove_files
    media.with_suffix(".en.forced.srt").write_bytes(b"subtitles")
    (media.parent / "movie.nfo").write_bytes(b"metadata")
    (media.parent / "poster.jpg").write_bytes(b"artwork")
    if not has_seerr:
        seerr.media.clear()
    jobs = ManualDeletionJobService(
        manual.resolve, manual.preview, manual.execute, repository=SQLiteDeletionRepository(tmp_path / "jobs.db")
    )
    try:
        command = ManualDeleteRequest(item_type=ItemType.MOVIE, radarr_movie_id=1, jellyfin_item_id="jf-id")
        preview = await jobs.preview(command)
        assert preview.plan.actions[0].details["nas_ownership_proof"]
        assert {action.system for action in preview.plan.actions} == {"radarr", "seerr"}
        assert media.exists()
        assert seerr.deleted_media_ids == []
        request = command.model_copy(update={"confirmed_plan_hash": preview.plan_hash, "idempotency_key": uuid4()})
        job = await jobs.submit(request)
        for _ in range(600):
            result = jobs.get(job.id)
            if result.status not in {ManualDeleteJobStatus.QUEUED, ManualDeleteJobStatus.RUNNING}:
                break
            await asyncio.sleep(0.02)
        assert result.status is (ManualDeleteJobStatus.COMPLETED if remove_files else ManualDeleteJobStatus.FAILED)
        assert seerr.deleted_media_ids == ([7] if remove_files and has_seerr else [])
        assert radarr.deleted_movie_ids == [1]
        assert media.exists() is not remove_files
        assert download.read_bytes() == b"torrent"
        assert downloader.deleted_hashes == []
    finally:
        await jobs.stop()


@pytest.mark.asyncio
async def test_nas_job_stops_if_a_file_changes_after_confirmation(tmp_path: Path, nas) -> None:
    media, _, _, radarr, seerr, _, manual = nas
    lock = asyncio.Lock()
    jobs = ManualDeletionJobService(
        manual.resolve,
        manual.preview,
        manual.execute,
        repository=SQLiteDeletionRepository(tmp_path / "jobs.db"),
        execution_lock=lock,
    )
    try:
        command = ManualDeleteRequest(item_type=ItemType.MOVIE, radarr_movie_id=1)
        preview = await jobs.preview(command)
        request = command.model_copy(update={"confirmed_plan_hash": preview.plan_hash, "idempotency_key": uuid4()})
        async with lock:
            job = await jobs.submit(request)
            media.write_bytes(b"new file contents")
        for _ in range(250):
            result = jobs.get(job.id)
            if result.status not in {ManualDeleteJobStatus.QUEUED, ManualDeleteJobStatus.RUNNING}:
                break
            await asyncio.sleep(0.02)
        assert result.status is ManualDeleteJobStatus.FAILED
        assert result.error_code == "plan_changed"
        assert radarr.deleted_movie_ids == []
        assert seerr.deleted_media_ids == []
    finally:
        await jobs.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("nas", "uses_torrent_file"), [("unmapped", False), ("mapped", True)], indirect=["nas"])
async def test_container_paths_cannot_hide_unverified_torrent_storage(nas, uses_torrent_file: bool) -> None:
    media, download, _, radarr, seerr, downloader, manual = nas
    if uses_torrent_file:
        download.unlink()
        download.hardlink_to(media)

    request = ManualDeleteRequest(item_type=ItemType.MOVIE, radarr_movie_id=1)
    result = await manual.preview(request, await manual.resolve(request))

    assert any(action.reason is FailureReason.OWNERSHIP_UNVERIFIABLE for action in result.actions)
    assert media.is_file()
    assert radarr.deleted_movie_ids == []
    assert seerr.deleted_media_ids == []
    assert downloader.deleted_hashes == []


@pytest.mark.asyncio
async def test_refresh_proof_verifies_absence_on_the_same_read_only_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "library"
    folder = root / "film"
    folder.mkdir(parents=True)
    movie = folder / "film.mkv"
    movie.write_bytes(b"fixture")
    mount = nas_ownership._Mount(tmp_path, "100", "nfs4", True)
    monkeypatch.setattr(nas_ownership, "_mounts", lambda: (mount,))
    storage = nas_ownership.SharedRemovalVerification(str(root))
    alias = folder / "alias.mkv"
    alias.symlink_to(movie)
    assert await storage.capture((str(folder),), catalogue_path=str(alias), directories=True) is None
    proof = await storage.capture((str(folder),), catalogue_path=str(movie), directories=True)
    assert proof is not None
    shutil.rmtree(folder)
    assert await storage.removal_verified((str(folder),), proof)

    mount = nas_ownership._Mount(tmp_path, "101", "nfs4", True)
    assert not await storage.removal_verified((str(folder),), proof)
    assert await storage.capture((str(folder),), catalogue_path=str(movie), directories=True) is None
