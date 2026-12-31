"""Path-scoped Jellyfin notification after independently verified Arr removal."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from pathlib import PurePosixPath
from typing import Literal, Protocol

from pydantic import TypeAdapter, ValidationError

from cleanarr.application.deletion_models import ProcessingResultResponse
from cleanarr.application.jellyfin_deletion import JellyfinDeletionPort, jellyfin_server_id
from cleanarr.application.ports import SonarrClientPort
from cleanarr.domain import ActionStatus, ItemType, MediaDeletionEvent, ProcessingResult
from cleanarr.domain.models import JellyfinRefreshTarget

_logger = logging.getLogger("cleanarr")
_TARGET = TypeAdapter(JellyfinRefreshTarget)
RefreshOutcome = Literal["requested", "not_verified", "unavailable", "already_absent"]


class RemovalVerificationPort(Protocol):
    async def capture(self, paths: Sequence[str], *, catalogue_path: str, directories: bool) -> str | None: ...

    async def removal_verified(self, paths: Sequence[str], proof: str) -> bool: ...


def _path(value: str | None) -> PurePosixPath | None:
    if not value or len(value) > 4096 or any(ord(char) < 32 for char in value) or "\\" in value:
        return None
    path = PurePosixPath(value)
    if path.anchor != "/" or not path.name or ".." in path.parts or str(path) != value:
        return None
    return path


async def capture_jellyfin_refresh_target(
    client: JellyfinDeletionPort,
    storage: RemovalVerificationPort,
    sonarr: SonarrClientPort,
    event: MediaDeletionEvent,
    result: ProcessingResult,
    *,
    item_id: str,
    sonarr_series_id: int | None,
) -> JellyfinRefreshTarget | None:
    """Tie the exact Jellyfin path and filesystem evidence to the manual plan."""
    try:
        async with asyncio.timeout(10):
            return await _capture(client, storage, sonarr, event, result, item_id, sonarr_series_id)
    except Exception:  # noqa: BLE001 - incomplete optional evidence leaves only a catalogue check
        return None


async def _capture(
    client: JellyfinDeletionPort,
    storage: RemovalVerificationPort,
    sonarr: SonarrClientPort,
    event: MediaDeletionEvent,
    result: ProcessingResult,
    item_id: str,
    sonarr_series_id: int | None,
) -> JellyfinRefreshTarget | None:
    folder = _path(event.fingerprint.path)
    if folder is None:
        return None
    matches = await client.find_items(ids=(item_id,))
    if len(matches) != 1 or matches[0].id != item_id or matches[0].type != event.item_type.value:
        return None
    catalogue = _path(matches[0].path)
    if catalogue is None:
        return None
    episode_ids: tuple[int, ...] = ()
    directories = event.item_type is not ItemType.SEASON
    if event.item_type is ItemType.SEASON and sonarr_series_id is not None:
        if catalogue == folder or not catalogue.is_relative_to(folder):
            return None
        episode_ids = _episode_files(result, ActionStatus.DRY_RUN)
        inventory = [file for file in await sonarr.list_episode_files(sonarr_series_id) if file.id in episode_ids]
        if not episode_ids or sorted(file.id for file in inventory) != list(episode_ids):
            return None
        paths = [_path(file.path) for file in inventory]
        if any(path is None or path == catalogue or not path.is_relative_to(catalogue) for path in paths):
            return None
        removal_paths = tuple(sorted(file.path for file in inventory))
    else:
        if not _folder_mutation(result, str(folder), event.item_type, ActionStatus.DRY_RUN):
            return None
        if event.item_type is ItemType.MOVIE and (catalogue == folder or not catalogue.is_relative_to(folder)):
            return None
        if event.item_type is ItemType.SERIES and catalogue != folder:
            return None
        removal_paths = (str(folder),)
    proof = await storage.capture(removal_paths, catalogue_path=str(catalogue), directories=directories)
    server_id = await jellyfin_server_id(client) if proof is not None else None
    if proof is None or server_id is None:
        return None
    return JellyfinRefreshTarget(item_id, server_id, str(catalogue), removal_paths, proof, episode_ids)


def _episode_files(result: ProcessingResult, status: ActionStatus) -> tuple[int, ...]:
    return tuple(
        sorted(
            value
            for action in result.actions
            if action.system == "sonarr" and action.action == "delete_episode_file" and action.status is status
            if type(value := action.details.get("episode_file_id")) is int
        )
    )


def _folder_mutation(result: ProcessingResult, folder: str, item_type: ItemType, status: ActionStatus) -> bool:
    operation = {
        ItemType.MOVIE: ("radarr", "delete_movie"),
        ItemType.SERIES: ("sonarr", "delete_series"),
    }.get(item_type)
    return any(
        (action.system, action.action) == operation and action.status is status and action.details.get("path") == folder
        for action in result.actions
    )


def bind_manual_refresh(event: MediaDeletionEvent, plan: ProcessingResultResponse) -> MediaDeletionEvent:
    """Carry a hash-confirmed target into the shared runner without persisting or accepting it from a client."""
    for action in plan.actions:
        if (
            action.system == "jellyfin"
            and action.action == "check_jellyfin_catalogue"
            and action.status is ActionStatus.DRY_RUN
        ):
            details = action.details.get("jellyfin_refresh")
            if details is not None:
                try:
                    target = _TARGET.validate_python(details)
                    if target.removal_paths:
                        return replace(event, manual_jellyfin_refresh=target)
                except ValidationError:
                    break
    return event


async def request_jellyfin_refresh(
    client: JellyfinDeletionPort,
    storage: RemovalVerificationPort,
    target: JellyfinRefreshTarget,
    result: ProcessingResult,
) -> RefreshOutcome:
    """Send a single notification after successful Arr actions and exact physical absence."""
    if target.episode_file_ids:
        if _episode_files(result, ActionStatus.DELETED) != target.episode_file_ids:
            return "not_verified"
    elif not _folder_mutation(result, target.removal_paths[0], result.event.item_type, ActionStatus.DELETED):
        return "not_verified"

    try:
        if not await storage.removal_verified(target.removal_paths, target.storage_proof):
            return "not_verified"
        async with asyncio.timeout(10):
            if await jellyfin_server_id(client) != target.server_id:
                return "not_verified"
            items = await client.find_items(ids=(target.item_id,))
            if len(items) == 0:
                return "already_absent"
            if (
                len(items) != 1
                or items[0].id != target.item_id
                or items[0].type != result.event.item_type.value
                or items[0].path != target.path
            ):
                return "not_verified"
            await client.report_media_updated(target.path)
    except Exception as exc:  # noqa: BLE001 - a notification failure cannot cause destructive replay
        _logger.warning(
            "Jellyfin refresh unconfirmed correlation_id=%s exception=%s",
            result.correlation_id,
            type(exc).__name__,
        )
        return "unavailable"
    return "requested"
