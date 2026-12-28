"""Jellyfin BoxSet collapsing must never hide collection members from safety checks.

API-key requests carry no Jellyfin user, and for those requests Jellyfin collapses
any recursive Movie/Series query into BoxSet rows unless ``CollapseBoxSetItems`` is
explicitly false. The fake below models that server behaviour (issue #58).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx
import pytest
import respx

from cleanarr.application.service import CascadeDeletionService
from cleanarr.domain import (
    ExternalServiceError,
    FailureReason,
    ItemType,
    MediaDeletionEvent,
    MediaFingerprint,
)
from cleanarr.infrastructure.clients import JellyfinServerClient

_MOVIES: list[dict[str, object]] = [
    {"Id": "movie-standalone", "Name": "Standalone", "Type": "Movie", "ProviderIds": {"Tmdb": "100"}},
    {"Id": "movie-saga-1", "Name": "Saga Part 1", "Type": "Movie", "ProviderIds": {"Tmdb": "201"}},
    {"Id": "movie-saga-2", "Name": "Saga Part 2", "Type": "Movie", "ProviderIds": {"Tmdb": "202", "Imdb": "tt202"}},
]
_COLLECTION_MEMBERS = {"movie-saga-1", "movie-saga-2"}
_BOXSET = {"Id": "boxset-saga", "Name": "Saga Collection", "Type": "BoxSet", "ProviderIds": {"Tmdb": "9000"}}


@dataclass
class _FakeJellyfin:
    """Models Jellyfin's null-user collapse rule for ``GET /Items``."""

    honour_collapse_flag: bool = True
    collapse_params: list[str | None] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        collapse = params.get("CollapseBoxSetItems")
        self.collapse_params.append(collapse)
        types = set(filter(None, params.get("IncludeItemTypes", "").split(",")))
        items = [item for item in _MOVIES if not types or item["Type"] in types]
        if "Ids" in params:
            # Jellyfin forces collapsing off for explicit ID lookups.
            wanted = set(params["Ids"].split(","))
            items = [item for item in items if item["Id"] in wanted]
            return httpx.Response(200, json={"Items": items, "TotalRecordCount": len(items)})
        collapses = collapse != "false" or not self.honour_collapse_flag
        if collapses and (not types or types & {"Movie", "Series"}):
            items = [item for item in items if item["Id"] not in _COLLECTION_MEMBERS] + [_BOXSET]
        start = int(params.get("StartIndex", "0"))
        limit = int(params.get("Limit", str(len(items))))
        return httpx.Response(200, json={"Items": items[start : start + limit], "TotalRecordCount": len(items)})


@dataclass
class _RecordingStrategy:
    calls: list[MediaDeletionEvent] = field(default_factory=list)

    async def handle(self, event: MediaDeletionEvent):  # type: ignore[no-untyped-def]
        self.calls.append(event)
        raise ExternalServiceError("radarr", "strategy reached")


@dataclass
class _RecordingStrategyFactory:
    strategy: _RecordingStrategy = field(default_factory=_RecordingStrategy)

    def for_item_type(self, item_type: ItemType) -> _RecordingStrategy:
        return self.strategy


def _deleted_movie(item_id: str, tmdb_id: int) -> MediaDeletionEvent:
    return MediaDeletionEvent(
        notification_type="ItemDeleted",
        item_type=ItemType.MOVIE,
        item_id=item_id,
        name="Movie",
        fingerprint=MediaFingerprint(tmdb_id=tmdb_id),
    )


@pytest.mark.asyncio
@respx.mock
async def test_provider_catalogue_disables_boxset_collapse_and_sees_collection_members() -> None:
    fake = _FakeJellyfin()
    respx.get("http://jellyfin/Items").mock(side_effect=fake)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(provider_ids=["tmdb.202"], include_types=["Movie"])
    finally:
        await client.close()

    assert [item.id for item in items] == ["movie-saga-2"]
    assert fake.collapse_params and set(fake.collapse_params) == {"false"}


@pytest.mark.asyncio
@respx.mock
async def test_targeted_and_library_reads_disable_boxset_collapse() -> None:
    fake = _FakeJellyfin()
    respx.get("http://jellyfin/Items").mock(side_effect=fake)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        targeted = await client.find_items(ids=["movie-saga-1"], include_types=["Movie"])
        library = await client.list_items(include_types=["Movie"])
    finally:
        await client.close()

    assert [item.id for item in targeted] == ["movie-saga-1"]
    assert sorted(item.id for item in library) == sorted(str(item["Id"]) for item in _MOVIES)
    assert all(item.type == "Movie" for item in library)
    assert set(fake.collapse_params) == {"false"}


@pytest.mark.asyncio
@respx.mock
async def test_cleanup_catalogue_disables_boxset_collapse() -> None:
    fake = _FakeJellyfin()
    respx.get("http://jellyfin/Items").mock(side_effect=fake)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items, truncated = await client.list_cleanup_items()
    finally:
        await client.close()

    assert truncated is False
    assert sorted(item.item_id for item in items) == sorted(str(item["Id"]) for item in _MOVIES)
    assert set(fake.collapse_params) == {"false"}


@pytest.mark.asyncio
@respx.mock
async def test_source_guard_blocks_cascade_when_moved_collection_member_is_still_present() -> None:
    """A collection member re-added under a new ID must still be found by provider ID."""

    respx.get("http://jellyfin/Items").mock(side_effect=_FakeJellyfin())
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    factory = _RecordingStrategyFactory()
    try:
        result = await CascadeDeletionService(factory, jellyfin=client).process(  # type: ignore[arg-type]
            _deleted_movie("old-saga-2-id", 202)
        )
    finally:
        await client.close()

    assert result.status.value == "ignored"
    assert result.actions[0].reason is FailureReason.SOURCE_STILL_PRESENT
    assert result.actions[0].details.get("jellyfin_item_id") == "movie-saga-2"
    assert factory.strategy.calls == []


@pytest.mark.asyncio
@respx.mock
async def test_source_guard_allows_cascade_for_absent_movie_in_library_with_collections() -> None:
    respx.get("http://jellyfin/Items").mock(side_effect=_FakeJellyfin())
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    factory = _RecordingStrategyFactory()
    try:
        result = await CascadeDeletionService(factory, jellyfin=client).process(  # type: ignore[arg-type]
            _deleted_movie("deleted-movie-id", 300)
        )
    finally:
        await client.close()

    assert [event.item_id for event in factory.strategy.calls] == ["deleted-movie-id"]
    assert result.actions[0].reason is FailureReason.DOWNSTREAM_ERROR


@pytest.mark.asyncio
@respx.mock
async def test_boxset_rows_still_fail_closed_when_server_ignores_collapse_flag() -> None:
    """If a server keeps collapsing, BoxSet rows must not be skipped as harmless."""

    respx.get("http://jellyfin/Items").mock(side_effect=_FakeJellyfin(honour_collapse_flag=False))
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    factory = _RecordingStrategyFactory()
    try:
        with pytest.raises(ExternalServiceError, match="out-of-scope"):
            await client.find_items(provider_ids=["tmdb.202"], include_types=["Movie"])
        result = await CascadeDeletionService(factory, jellyfin=client).process(  # type: ignore[arg-type]
            _deleted_movie("old-saga-2-id", 202)
        )
    finally:
        await client.close()

    assert result.status.value == "partial_failure"
    assert result.actions[0].reason is FailureReason.SOURCE_UNVERIFIABLE
    assert result.actions[0].details["lookup_stage"] == "provider_catalogue"
    assert "out-of-scope" in result.actions[0].details["error"]
    assert factory.strategy.calls == []
