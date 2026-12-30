#!/usr/bin/env python3
"""Verify path notification against pinned Jellyfin and a disposable read-only NFS mount."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
from cleanarr.application.jellyfin_refresh import (
    capture_jellyfin_refresh_target,
    request_jellyfin_refresh,
)
from cleanarr.domain import (
    ActionResult,
    ActionStatus,
    ItemType,
    MediaDeletionEvent,
    MediaFingerprint,
    OverallStatus,
    ProcessingResult,
    SonarrEpisodeFile,
)
from cleanarr.infrastructure.clients import JellyfinServerClient
from cleanarr.infrastructure.nas_ownership import SharedRemovalVerification
from run import COMPOSE_FILE, _bootstrap_jellyfin


def _until[T](check: Callable[[], T | None], *, seconds: float = 60) -> T:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.25)
    raise AssertionError("Jellyfin did not reach the expected fixture state")


def _docker(*args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(
        ["docker", *args], env=env, stderr=subprocess.STDOUT, text=True
    ).strip()


@contextmanager
def _jellyfin(root: Path):
    env = {**os.environ, "CLEANARR_COMPAT_RUNTIME": str(root)}
    compose = _docker(
        "compose", "--file", str(COMPOSE_FILE), "config", "--format", "json", env=env
    )
    image = json.loads(compose)["services"]["jellyfin"]["image"]
    name = f"cleanarr-refresh-{uuid4().hex[:12]}"
    _docker(
        "run",
        "--detach",
        "--rm",
        "--name",
        name,
        "--publish",
        "127.0.0.1::8096",
        "--mount",
        f"type=bind,source={root},target={root},readonly",
        image,
    )
    try:
        port = _docker("port", name, "8096/tcp").rsplit(":", 1)[1]
        base = f"http://127.0.0.1:{port}"
        yield name, base, _bootstrap_jellyfin(base)
    finally:
        _docker("stop", "--time", "10", name)


def _prepare_sample(path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:size=320x180:rate=24:duration=1",
            "-an",
            "-c:v",
            "libx264",
            str(path),
        ],
        check=True,
    )


class _SonarrFiles:
    """Return the Arr episode files for the generated fixture."""

    def __init__(self, episode_path: Path) -> None:
        self._episode_path = str(episode_path)

    async def list_episode_files(self, series_id: int) -> Sequence[SonarrEpisodeFile]:
        assert series_id == 1
        return (SonarrEpisodeFile(11, self._episode_path, None, 1),)


class _RecordingJellyfin(JellyfinServerClient):
    def __init__(self, base: str, token: str) -> None:
        super().__init__(base_url=base, api_key=token, timeout_seconds=5)
        self.notifications: list[str] = []

    async def report_media_updated(self, path: str) -> None:
        self.notifications.append(path)
        await super().report_media_updated(path)


def _result(
    event: MediaDeletionEvent,
    system: str,
    operation: str,
    status: ActionStatus,
    details: dict[str, object],
) -> ProcessingResult:
    return ProcessingResult(
        event,
        OverallStatus.SUCCESS,
        (ActionResult(system, operation, status, operation, details=details),),
    )


def _cases(
    writer: Path, reader: Path, name: str, base: str, token: str, sample: Path
) -> None:
    def media(relative: str) -> Path:
        target = writer / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sample, target)
        return reader / relative

    def episode(series: str, season: int, number: int) -> Path:
        return media(
            f"tv/{series}/Season {season:02d}/{series} S{season:02d}E{number:02d}.mp4"
        )

    movie = media("movies/Fixture Movie (2026)/Fixture Movie (2026).mp4")
    neighbor = media("movies/Fixture Neighbor (2026)/Fixture Neighbor (2026).mp4")
    season_kept = episode("Fixture Kept Season", 1, 1)
    season_removed = episode("Fixture Removed Season", 1, 1)
    series_removed = episode("Fixture Removed Series", 1, 1)
    episode("Fixture Kept Season", 2, 1)
    episode("Fixture Removed Season", 2, 1)

    with httpx.Client(
        base_url=base,
        headers={"Authorization": f'MediaBrowser Token="{token}"'},
        timeout=12,
    ) as api:
        options = api.get("/System/Configuration").raise_for_status().json()
        options["LibraryMonitorDelay"] = 1
        api.post("/System/Configuration", json=options).raise_for_status()
        for title, content_type, folder in (
            ("Refresh Movies", "movies", "movies"),
            ("Refresh TV", "tvshows", "tv"),
        ):
            api.post(
                "/Library/VirtualFolders",
                params={
                    "name": title,
                    "collectionType": content_type,
                    "paths": str(reader / folder),
                },
                json={
                    "LibraryOptions": {
                        "EnableRealtimeMonitor": False,
                        "TypeOptions": [
                            {
                                "Type": kind.value,
                                "MetadataFetchers": [],
                                "ImageFetchers": [],
                            }
                            for kind in ItemType
                        ],
                    }
                },
            ).raise_for_status()
        api.post("/Library/Refresh").raise_for_status()

        def items() -> dict[str, dict[str, str]]:
            payload = (
                api.get(
                    "/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Movie,Series,Season,Episode",
                        "Fields": "Path",
                        "CollapseBoxSetItems": "false",
                    },
                )
                .raise_for_status()
                .json()
            )
            return {item["Path"]: item for item in payload["Items"] if item.get("Path")}

        expected_items = {
            str(path)
            for path in (
                movie,
                neighbor,
                season_kept,
                season_kept.parent,
                season_removed,
                season_removed.parent,
                series_removed,
                series_removed.parent.parent,
            )
        }

        def indexed_items() -> dict[str, dict[str, str]] | None:
            catalogue = items()
            return catalogue if expected_items <= catalogue.keys() else None

        known = _until(indexed_items, seconds=90)
        _until(
            lambda: all(
                task["State"] == "Idle"
                for task in api.get("/ScheduledTasks").raise_for_status().json()
                if task["Key"] == "RefreshLibrary"
            )
        )

        async def run(
            kind: ItemType,
            catalogue_path: Path,
            arr_parent: Path,
            removal: Path,
            absent_file: Path,
            expected_scan: Path,
            *,
            prove_pending: bool = False,
        ) -> None:
            item_id = known[str(catalogue_path)]["Id"]
            event = MediaDeletionEvent(
                "ItemDeleted",
                kind,
                f"manual:fixture:{kind.value}",
                "Fixture",
                MediaFingerprint(path=str(arr_parent), path_namespace="arr"),
                season_number=1 if kind is ItemType.SEASON else None,
            )
            system, operation, details = {
                ItemType.MOVIE: ("radarr", "delete_movie", {"path": str(removal)}),
                ItemType.SERIES: ("sonarr", "delete_series", {"path": str(removal)}),
                ItemType.SEASON: (
                    "sonarr",
                    "delete_episode_file",
                    {"episode_file_id": 11},
                ),
            }[kind]
            preview = _result(event, system, operation, ActionStatus.DRY_RUN, details)
            completed = _result(event, system, operation, ActionStatus.DELETED, details)
            storage = SharedRemovalVerification(str(reader))
            adapter = _RecordingJellyfin(base, token)
            try:
                target = await capture_jellyfin_refresh_target(
                    adapter,
                    storage,
                    _SonarrFiles(absent_file),  # type: ignore[arg-type] -- only the episode-file read is used
                    event,
                    preview,
                    item_id=item_id,
                    sonarr_series_id=1 if kind is ItemType.SEASON else None,
                )
                assert target is not None and target.path == str(catalogue_path)
                assert adapter.notifications == []
                if prove_pending:
                    assert (
                        await request_jellyfin_refresh(
                            adapter, storage, target, completed
                        )
                        == "not_verified"
                    )
                    assert adapter.notifications == []
                start = len(_docker("logs", name).splitlines())
                writer_target = writer / removal.relative_to(reader)
                if writer_target.is_dir():
                    shutil.rmtree(writer_target)
                else:
                    writer_target.unlink()
                assert (
                    await request_jellyfin_refresh(adapter, storage, target, completed)
                    == "requested"
                )
                assert adapter.notifications == [str(catalogue_path)]
                _until(lambda: str(absent_file) not in items())
                assert str(neighbor) in items()
                messages = _docker("logs", name).splitlines()[start:]
                assert any(
                    f"({expected_scan}) will be refreshed." in row for row in messages
                ), f"Jellyfin did not select the expected folder for {kind.value}"
                assert not any("Validating media library" in row for row in messages)
                print(
                    f"{kind.value}: {catalogue_path.relative_to(reader)} -> {expected_scan.relative_to(reader)}",
                    flush=True,
                )
            finally:
                await adapter.close()

        movie_folder = movie.parent
        season_kept_folder = season_kept.parent
        season_removed_folder = season_removed.parent
        removed_series_folder = series_removed.parent.parent
        asyncio.run(
            run(
                ItemType.MOVIE,
                movie,
                movie_folder,
                movie_folder,
                movie,
                reader / "movies",
                prove_pending=True,
            )
        )
        asyncio.run(
            run(
                ItemType.SEASON,
                season_kept_folder,
                season_kept_folder.parent,
                season_kept,
                season_kept,
                season_kept_folder,
            )
        )
        asyncio.run(
            run(
                ItemType.SEASON,
                season_removed_folder,
                season_removed_folder.parent,
                season_removed_folder,
                season_removed,
                season_removed_folder.parent,
            )
        )
        asyncio.run(
            run(
                ItemType.SERIES,
                removed_series_folder,
                removed_series_folder,
                removed_series_folder,
                series_removed,
                reader / "tv",
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_root", type=Path)
    parser.add_argument("mount_root", type=Path)
    args = parser.parse_args()
    fixture = f"library-{uuid4().hex[:12]}"
    writer = args.export_root.resolve(strict=True) / fixture
    reader = args.mount_root.resolve(strict=True) / fixture
    writer.mkdir()
    assert reader.is_dir()
    with tempfile.TemporaryDirectory(prefix="cleanarr-refresh-") as temp:
        sample = Path(temp) / "fixture.mp4"
        _prepare_sample(sample)
        with _jellyfin(reader) as (name, base, token):
            print(
                f"Jellyfin {httpx.get(f'{base}/System/Info/Public', timeout=5).raise_for_status().json()['Version']}"
            )
            _cases(writer, reader, name, base, token, sample)


if __name__ == "__main__":
    main()
