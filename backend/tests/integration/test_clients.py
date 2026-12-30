"""HTTP adapter tests."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from cleanarr.domain import (
    AuthenticationError,
    DownloadControlAction,
    DownloadControlOutcome,
    ExternalServiceError,
    ResourceNotFoundError,
    SeerrRequest,
    TorrentState,
)
from cleanarr.domain.config import TorrentRemovalPolicy
from cleanarr.infrastructure.clients import (
    JellyfinServerClient,
    NullDownloaderClient,
    QbittorrentClient,
    RadarrClient,
    SeerrClient,
    SonarrClient,
)


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_reports_exact_path_as_a_catalogue_update() -> None:
    path = "/jellyfin/Movies/Test folder/test movie.mkv"
    route = respx.post("http://jellyfin/Library/Media/Updated").respond(204)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        await client.report_media_updated(path)
    finally:
        await client.close()
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {"Updates": [{"Path": path}]}


class _ChunkedArtworkStream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks
        self.iterated = False

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        self.iterated = True
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
@respx.mock
async def test_service_clients_report_versions_from_documented_status_contracts() -> None:
    respx.get("http://radarr/api/v3/system/status").respond(json={"version": "5.1.0"})
    respx.get("http://sonarr/api/v3/system/status").respond(json={"version": "4.2.0"})
    respx.get("http://seerr/api/v1/status").respond(json={"version": "2.7.0"})
    respx.get("http://jellyfin/System/Info").respond(json={"Version": "10.11.0"})
    clients = [
        RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5),
        SonarrClient(base_url="http://sonarr/api/v3", api_key="key", timeout_seconds=5),
        SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5),
        JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5),
    ]
    try:
        versions = [await client.get_version() for client in clients]
    finally:
        for client in clients:
            await client.close()

    assert versions == ["5.1.0", "4.2.0", "2.7.0", "10.11.0"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_ping_validates_the_configured_token() -> None:
    respx.get("http://jellyfin/System/Info").respond(status_code=401)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="wrong", timeout_seconds=5)
    try:
        with pytest.raises(AuthenticationError):
            await client.ping()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_artwork_uses_authenticated_primary_route_and_accepts_safe_mime() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == 'MediaBrowser Token="artwork-secret"'
        assert "artwork-secret" not in str(request.url)
        return httpx.Response(200, headers={"content-type": "image/webp"}, content=b"poster")

    route = respx.get("http://jellyfin/Items/jf-1/Images/Primary").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="artwork-secret", timeout_seconds=5)
    try:
        artwork = await client.get_primary_artwork("jf-1")
    finally:
        await client.close()

    assert route.call_count == 1
    assert artwork is not None
    assert artwork.content == b"poster"
    assert artwork.media_type == "image/webp"


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_artwork_rejects_oversized_content_length_without_reading_body() -> None:
    stream = _ChunkedArtworkStream(b"must-not-be-read")
    respx.get("http://jellyfin/Items/jf-2/Images/Primary").respond(
        status_code=200,
        headers={"content-type": "image/jpeg", "content-length": str(5 * 1024 * 1024 + 1)},
        stream=stream,
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="maximum size"):
            await client.get_primary_artwork("jf-2")
    finally:
        await client.close()

    assert stream.iterated is False


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_artwork_stops_chunked_body_at_the_five_mib_bound() -> None:
    stream = _ChunkedArtworkStream(b"a" * (3 * 1024 * 1024), b"b" * (3 * 1024 * 1024))
    respx.get("http://jellyfin/Items/jf-3/Images/Primary").respond(
        status_code=200,
        headers={"content-type": "image/avif"},
        stream=stream,
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="maximum size"):
            await client.get_primary_artwork("jf-3")
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_artwork_missing_unsupported_and_timeout_are_safe() -> None:
    missing = respx.get("http://jellyfin/Items/missing/Images/Primary").respond(status_code=404)
    unsupported = respx.get("http://jellyfin/Items/svg/Images/Primary").respond(
        status_code=200, headers={"content-type": "image/svg+xml"}, content=b"<svg/>"
    )
    timed_out = respx.get("http://jellyfin/Items/slow/Images/Primary").mock(
        side_effect=httpx.ReadTimeout("private-token must stay private")
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="private-token", timeout_seconds=5)
    try:
        assert await client.get_primary_artwork("missing") is None
        with pytest.raises(ExternalServiceError, match="unsupported artwork type"):
            await client.get_primary_artwork("svg")
        with pytest.raises(ExternalServiceError, match="timed out") as exc_info:
            await client.get_primary_artwork("slow")
    finally:
        await client.close()

    assert "private-token" not in str(exc_info.value)
    assert missing.called and unsupported.called and timed_out.called


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_library_pages_beyond_first_response_without_silent_truncation() -> None:
    starts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        starts.append(start)
        count = 500 if start == 0 else 1
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Id": f"jf-{start + index}",
                        "Name": f"Movie {start + index}",
                        "Type": "Movie",
                        "ProviderIds": {"Tmdb": str(start + index)},
                    }
                    for index in range(count)
                ],
                "TotalRecordCount": 501,
            },
        )

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.list_items(include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 2
    assert starts == [0, 500]
    assert len(items) == 501
    assert items[-1].id == "jf-500"


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_targeted_lookup_uses_exact_id_without_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["Ids"] == "episode-1"
        assert request.url.params["IncludeItemTypes"] == "Episode"
        assert "StartIndex" not in request.url.params
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Id": "episode-1",
                        "Name": "Episode 1",
                        "Type": "Episode",
                        "ProviderIds": {"Imdb": "tt123"},
                    }
                ],
                "TotalRecordCount": 1,
            },
        )

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(ids=["episode-1"], include_types=["Episode"])
    finally:
        await client.close()

    assert route.call_count == 1
    assert [item.id for item in items] == ["episode-1"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_targeted_lookup_supports_provider_id_fallback() -> None:
    route = respx.get("http://jellyfin/Items").respond(
        json={
            "Items": [
                {
                    "Id": "new-id",
                    "Name": "Movie",
                    "Type": "Movie",
                    "ProviderIds": {"Imdb": "TT123", "Tmdb": "42"},
                },
                {
                    "Id": "unrelated-id",
                    "Name": "Unrelated",
                    "Type": "Movie",
                    "ProviderIds": {"Tmdb": "99"},
                },
            ],
            "TotalRecordCount": 2,
        }
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(
            provider_ids=["tmdb.42", "imdb.tt123"],
            include_types=["Movie"],
        )
    finally:
        await client.close()

    assert route.call_count == 1
    assert route.calls[0].request.url.params["IncludeItemTypes"] == "Movie"
    assert route.calls[0].request.url.params["Limit"] == "500"
    assert route.calls[0].request.url.params["StartIndex"] == "0"
    assert route.calls[0].request.url.params["EnableTotalRecordCount"] == "true"
    assert "AnyProviderIdEquals" not in route.calls[0].request.url.params
    assert items[0].imdb_id == "TT123"
    assert [item.id for item in items] == ["new-id"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_paginates_complete_catalogue_over_1000_items() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        assert request.url.params["Limit"] == "500"
        assert request.url.params["EnableTotalRecordCount"] == "true"
        assert "AnyProviderIdEquals" not in request.url.params
        page = [
            {
                "Id": f"movie-{index}",
                "Name": f"Movie {index}",
                "Type": "Movie",
                "ProviderIds": {"Imdb": f"tt{index}"},
            }
            for index in range(start, min(start + 500, 1001))
        ]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": 1001})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(provider_ids=["imdb.TT1000"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 3
    assert [item.id for item in items] == ["movie-1000"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_restarts_after_catalogue_shrinks_and_requires_stable_pass() -> None:
    scan = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal scan
        start = int(request.url.params["StartIndex"])
        if start == 0:
            scan += 1
        total = 1001 if scan == 1 and start == 0 else 501
        end = min(start + 500, total)
        page = [
            {
                "Id": f"movie-{index}",
                "Name": f"Movie {index}",
                "Type": "Movie",
                "ProviderIds": {"Imdb": f"tt{index}"},
            }
            for index in range(start, end)
        ]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": total})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        present = await client.find_items(provider_ids=["imdb.tt500"], include_types=["Movie"])
        absent = await client.find_items(provider_ids=["imdb.tt1000"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 6
    assert [item.id for item in present] == ["movie-500"]
    assert absent == []


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_restarts_after_last_page_shrink_before_bounds_guard() -> None:
    scan = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal scan
        start = int(request.url.params["StartIndex"])
        if start == 0:
            scan += 1
        if scan == 1:
            total = 1000
            end = 500 if start == 0 else 1000
        else:
            total = 980
            end = min(start + 500, total)
        page = [
            {
                "Id": f"movie-{index}",
                "Name": f"Movie {index}",
                "Type": "Movie",
                "ProviderIds": {"Imdb": f"tt{index}"},
            }
            for index in range(start, end)
        ]
        response_total = 980 if scan == 1 and start > 0 else total
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": response_total})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(provider_ids=["imdb.tt979"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 4
    assert [item.id for item in items] == ["movie-979"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_restarts_when_shrink_moves_below_current_offset() -> None:
    scan = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal scan
        start = int(request.url.params["StartIndex"])
        if start == 0:
            scan += 1
        if scan == 1 and start == 0:
            total = 1001
        elif scan == 1:
            total = 400
        else:
            total = 400
        end = min(start + 500, total)
        page = [
            {
                "Id": f"movie-{index}",
                "Name": f"Movie {index}",
                "Type": "Movie",
                "ProviderIds": {"Imdb": f"tt{index}"},
            }
            for index in range(start, end)
        ]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": total})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(provider_ids=["imdb.tt399"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 3
    assert [item.id for item in items] == ["movie-399"]


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_rejects_catalogue_churn_after_two_passes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        total = 1001 if start == 0 else 501
        page = [
            {"Id": f"movie-{index}", "Name": "Movie", "Type": "Movie", "ProviderIds": {}}
            for index in range(start, min(start + 500, total))
        ]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": total})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="changed repeatedly"):
            await client.find_items(provider_ids=["tmdb.42"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 4


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_rejects_expanding_catalogue_churn_after_two_passes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        total = 501 if start == 0 else 1001
        page = [
            {"Id": f"movie-{index}", "Name": "Movie", "Type": "Movie", "ProviderIds": {}}
            for index in range(start, min(start + 500, total))
        ]
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": total})

    route = respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="changed repeatedly"):
            await client.find_items(provider_ids=["tmdb.42"], include_types=["Movie"])
    finally:
        await client.close()

    assert route.call_count == 4


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_rejects_incomplete_catalogue_after_first_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        page = [{"Id": "movie-1", "Name": "Movie", "Type": "Movie", "ProviderIds": {"Tmdb": "1"}}] if start == 0 else []
        return httpx.Response(200, json={"Items": page, "TotalRecordCount": 501})

    respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="incomplete provider catalogue"):
            await client.find_items(provider_ids=["tmdb.1"], include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_targeted_lookup_rejects_partial_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Items": (
                    [{"Id": "one", "Name": "One", "Type": "Movie", "ProviderIds": {}}]
                    if request.url.params["StartIndex"] == "0"
                    else []
                ),
                "TotalRecordCount": 2,
            },
        )

    respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="incomplete provider catalogue"):
            await client.find_items(provider_ids=["tmdb.42"], include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_rejects_large_inventory() -> None:
    respx.get("http://jellyfin/Items").respond(
        json={
            "Items": [],
            "TotalRecordCount": 20_001,
        }
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="safe bounded limit"):
            await client.find_items(provider_ids=["tmdb.42"], include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_provider_lookup_rejects_missing_total_count() -> None:
    respx.get("http://jellyfin/Items").respond(
        json={"Items": [{"Id": "one", "Name": "One", "Type": "Movie", "ProviderIds": {}}]}
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="unverifiable provider catalogue metadata"):
            await client.find_items(provider_ids=["tmdb.42"], include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_exact_lookup_rejects_out_of_scope_or_duplicate_rows() -> None:
    respx.get("http://jellyfin/Items").respond(
        json={
            "Items": [
                {"Id": "other", "Name": "Other", "Type": "Movie", "ProviderIds": {}},
                {"Id": "other", "Name": "Other", "Type": "Movie", "ProviderIds": {}},
            ],
            "TotalRecordCount": 2,
        }
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="inconsistent targeted lookup items"):
            await client.find_items(ids=["requested"], include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_library_rejects_a_premature_empty_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["StartIndex"])
        items = (
            [
                {
                    "Id": f"jf-{index}",
                    "Name": f"Movie {index}",
                    "Type": "Movie",
                    "ProviderIds": {"Tmdb": str(index)},
                }
                for index in range(500)
            ]
            if start == 0
            else []
        )
        return httpx.Response(200, json={"Items": items, "TotalRecordCount": 1000})

    respx.get("http://jellyfin/Items").mock(side_effect=handler)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="incomplete library catalogue"):
            await client.list_items(include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "total"),
    [
        ([{"Id": "jf-1", "Name": "Movie", "Type": "Movie", "ProviderIds": {"Tmdb": "1"}}], 0),
        (
            [
                {"Id": "jf-1", "Name": "Movie 1", "Type": "Movie", "ProviderIds": {"Tmdb": "1"}},
                {"Id": "jf-2", "Name": "Movie 2", "Type": "Movie", "ProviderIds": {"Tmdb": "2"}},
            ],
            1,
        ),
    ],
)
@respx.mock
async def test_jellyfin_library_rejects_items_beyond_reported_total(items: list[dict[str, object]], total: int) -> None:
    respx.get("http://jellyfin/Items").respond(json={"Items": items, "TotalRecordCount": total})
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="inconsistent library metadata"):
            await client.list_items(include_types=["Movie"])
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_delete_encodes_one_path_segment_and_rejects_empty_ids() -> None:
    traversal = respx.delete("http://jellyfin/Items/..%2FUsers").respond(status_code=204)
    query_like = respx.delete("http://jellyfin/Items/abc%3Fx%3D%2FUsers").respond(status_code=204)
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        await client.delete_item("../Users")
        await client.delete_item("abc?x=/Users")
        with pytest.raises(ResourceNotFoundError, match="not found"):
            await client.delete_item("   ")
    finally:
        await client.close()

    assert traversal.called and query_like.called


@pytest.mark.asyncio
@respx.mock
async def test_radarr_client_parses_movies_and_history() -> None:
    respx.get("http://radarr/api/v3/movie").respond(
        json=[{"id": 1, "title": "Movie", "path": "/data/movie", "tmdbId": 10, "imdbId": "tt10"}]
    )
    respx.get("http://radarr/api/v3/history/movie").respond(
        json=[
            {
                "id": 100,
                "movieId": 1,
                "eventType": "grabbed",
                "downloadId": "HASH10",
                "data": {"torrentInfoHash": "HASH10"},
            }
        ]
    )

    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        movies = await client.list_movies()
        history = await client.list_movie_history(1)
    finally:
        await client.close()

    assert movies[0].tmdb_id == 10
    assert history[0].download_id == "HASH10"


@pytest.mark.asyncio
@respx.mock
async def test_radarr_download_history_uses_bounded_download_id_filter() -> None:
    download_id = "HASH /? encoded"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v3/history"
        assert request.url.params["downloadId"] == download_id
        assert request.url.params["page"] == "1"
        assert request.url.params["pageSize"] == "1000"
        return httpx.Response(
            200,
            json={
                "page": 1,
                "pageSize": 1000,
                "totalRecords": 1,
                "records": [
                    {
                        "id": 100,
                        "movieId": 1,
                        "eventType": "grabbed",
                        "downloadId": download_id,
                        "data": {},
                    }
                ],
            },
        )

    route = respx.get("http://radarr/api/v3/history").mock(side_effect=handler)
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        records = await client.list_download_history(download_id)
    finally:
        await client.close()

    assert route.call_count == 1
    assert records[0].download_id == download_id


@pytest.mark.asyncio
@respx.mock
async def test_radarr_download_history_accepts_omitted_optional_data() -> None:
    respx.get("http://radarr/api/v3/history").respond(
        json={
            "totalRecords": 1,
            "records": [{"id": 100, "movieId": 1, "eventType": "grabbed", "downloadId": "HASH10"}],
        }
    )
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        records = await client.list_download_history("HASH10")
    finally:
        await client.close()

    assert records[0].imported_path is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_id", "movie_id"),
    [(True, 1), (0, 1), (-1, 1), (100, True), (100, 0), (100, -1)],
)
@respx.mock
async def test_radarr_download_history_rejects_nonpositive_or_boolean_ids(record_id: object, movie_id: object) -> None:
    respx.get("http://radarr/api/v3/history").respond(
        json={
            "totalRecords": 1,
            "records": [
                {
                    "id": record_id,
                    "movieId": movie_id,
                    "eventType": "grabbed",
                    "downloadId": "HASH10",
                }
            ],
        }
    )
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="invalid download history records"):
            await client.list_download_history("HASH10")
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_radarr_download_history_rejects_records_beyond_reported_total() -> None:
    respx.get("http://radarr/api/v3/history").respond(
        json={
            "totalRecords": 1,
            "records": [
                {"id": 100, "movieId": 1, "eventType": "grabbed", "downloadId": "HASH10"},
                {"id": 101, "movieId": 1, "eventType": "imported", "downloadId": "HASH10"},
            ],
        }
    )
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="beyond the reported download history"):
            await client.list_download_history("HASH10")
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_radarr_download_history_rejects_incomplete_or_excessive_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "totalRecords": 10_001,
                "records": [],
            },
        )

    respx.get("http://radarr/api/v3/history").mock(side_effect=handler)
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="safe bounded limit"):
            await client.list_download_history("HASH10")
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_radarr_download_history_rejects_premature_empty_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"totalRecords": 2, "records": []})

    respx.get("http://radarr/api/v3/history").mock(side_effect=handler)
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="incomplete download history"):
            await client.list_download_history("HASH10")
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_sonarr_client_parses_series_and_episode_data() -> None:
    respx.get("http://sonarr/api/v3/series").respond(
        json=[{"id": 5, "title": "Show", "path": "/data/show", "tvdbId": 20, "tmdbId": 21, "imdbId": "tt21"}]
    )
    respx.get("http://sonarr/api/v3/history/series").respond(
        json=[
            {
                "id": 200,
                "seriesId": 5,
                "episodeId": 77,
                "eventType": "grabbed",
                "downloadId": "HASH20",
                "data": {"releaseType": "MultiEpisode"},
            }
        ]
    )
    respx.get("http://sonarr/api/v3/episode").respond(
        json=[
            {
                "id": 77,
                "seriesId": 5,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "episodeFileId": 700,
                "hasFile": True,
                "monitored": True,
            }
        ]
    )
    respx.get("http://sonarr/api/v3/episodeFile").respond(
        json=[{"id": 700, "path": "/data/show/S01E01.mkv", "relativePath": "S01E01.mkv", "seasonNumber": 1}]
    )

    client = SonarrClient(base_url="http://sonarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        series = await client.list_series()
        history = await client.list_series_history(5)
        episodes = await client.list_episodes(5)
        episode_files = await client.list_episode_files(5)
    finally:
        await client.close()

    assert series[0].tvdb_id == 20
    assert history[0].download_id == "HASH20"
    assert episodes[0].episode_file_id == 700
    assert episode_files[0].path.endswith("S01E01.mkv")


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_parses_media_requests_and_issues() -> None:
    media_route = respx.get("http://seerr/api/v1/media").respond(
        json={
            "pageInfo": {"pages": 1, "page": 1},
            "results": [
                {"id": 1, "mediaType": "tv", "tmdbId": 5, "tvdbId": 6, "imdbId": "tt5", "jellyfinMediaId": "jf"}
            ],
        }
    )
    respx.get("http://seerr/api/v1/request").respond(
        json={
            "pageInfo": {"results": 1},
            "results": [
                {
                    "id": 2,
                    "type": "tv",
                    "is4k": False,
                    "serverId": 0,
                    "profileId": 1,
                    "rootFolder": "/data",
                    "languageProfileId": None,
                    "requestedBy": {"id": 1},
                    "tags": [2],
                    "media": {"id": 1},
                    "seasons": [{"seasonNumber": 1}],
                }
            ],
        }
    )
    respx.get("http://seerr/api/v1/issue").respond(
        json={
            "pageInfo": {"results": 1},
            "results": [{"id": 3, "problemSeason": 1, "problemEpisode": 2, "media": {"id": 1}}],
        }
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        media = await client.list_media()
        requests = await client.list_requests()
        issues = await client.list_issues()
    finally:
        await client.close()

    assert media[0].jellyfin_media_id == "jf"
    assert requests[0].season_numbers == (1,)
    assert issues[0].problem_episode == 2
    assert media_route.calls[0].request.url.params["skip"] == "0"
    assert "page" not in media_route.calls[0].request.url.params


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_tolerates_null_tags() -> None:
    respx.get("http://seerr/api/v1/request").respond(
        json={
            "pageInfo": {"results": 1},
            "results": [
                {
                    "id": 2,
                    "type": "movie",
                    "is4k": False,
                    "serverId": 0,
                    "profileId": 1,
                    "rootFolder": "/data",
                    "languageProfileId": None,
                    "requestedBy": {"id": 1},
                    "tags": None,
                    "media": {"id": 1},
                    "seasons": None,
                }
            ],
        }
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        requests = await client.list_requests()
    finally:
        await client.close()

    assert requests == [
        SeerrRequest(
            id=2,
            media_id=1,
            media_type="movie",
            season_numbers=(),
            is_4k=False,
            server_id=0,
            profile_id=1,
            root_folder="/data",
            language_profile_id=None,
            requested_by_id=1,
            tags=(),
        )
    ]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_seerr_client_adds_xsrf_cookie_and_header_for_mutations(scheme: str) -> None:
    base_url = f"{scheme}://seerr/api/v1"
    head_route = respx.head(f"{base_url}/request/2").respond(
        status_code=405,
        headers=[
            ("set-cookie", "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"),
            ("set-cookie", "_csrf=test-cookie; Path=/; HttpOnly; Secure; SameSite=Strict"),
        ],
    )
    delete_route = respx.delete(f"{base_url}/request/2").respond(status_code=204)

    client = SeerrClient(base_url=base_url, api_key="key", timeout_seconds=5)
    try:
        await client.delete_request(2)
    finally:
        await client.close()

    assert head_route.called
    assert delete_route.called
    assert delete_route.calls[0].request.headers["X-XSRF-TOKEN"] == "test-xsrf-token"
    assert delete_route.calls[0].request.headers["X-Api-Key"] == "key"
    cookie_header = delete_route.calls[0].request.headers["Cookie"]
    assert "_csrf=test-cookie" in cookie_header
    assert "XSRF-TOKEN=test-xsrf-token" in cookie_header


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_preserves_existing_cookies_for_mutations() -> None:
    respx.head("http://seerr/api/v1/request/2").respond(
        status_code=405,
        headers=[
            ("set-cookie", "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"),
            ("set-cookie", "_csrf=test-cookie; Path=/; HttpOnly; Secure; SameSite=Strict"),
        ],
    )
    delete_route = respx.delete("http://seerr/api/v1/request/2").respond(status_code=204)

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        await client._request_with_xsrf(
            "DELETE",
            "/request/2",
            expected_statuses={204},
            headers={"Cookie": "existing=value; _csrf=stale-secret; XSRF-TOKEN=stale-token"},
        )
    finally:
        await client.close()

    cookie_header = delete_route.calls[0].request.headers["Cookie"]
    assert "existing=value" in cookie_header
    assert "_csrf=test-cookie" in cookie_header
    assert "XSRF-TOKEN=test-xsrf-token" in cookie_header
    assert "stale-secret" not in cookie_header
    assert "stale-token" not in cookie_header


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_mutates_without_xsrf_headers_when_csrf_is_disabled() -> None:
    respx.head("http://seerr/api/v1/request/2").respond(status_code=405)
    delete_route = respx.delete("http://seerr/api/v1/request/2").respond(status_code=204)

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        await client.delete_request(2)
    finally:
        await client.close()

    assert delete_route.called
    assert "X-XSRF-TOKEN" not in delete_route.calls[0].request.headers
    assert "Cookie" not in delete_route.calls[0].request.headers


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_requires_complete_csrf_cookie_pair() -> None:
    respx.head("http://seerr/api/v1/request/2").respond(
        status_code=405,
        headers={"set-cookie": "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"},
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="_csrf missing"):
            await client.delete_request(2)
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_seerr_client_reports_mutation_forbidden_as_downstream_error() -> None:
    respx.head("http://seerr/api/v1/request/2").respond(
        status_code=405,
        headers=[
            ("set-cookie", "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"),
            ("set-cookie", "_csrf=test-cookie; Path=/; HttpOnly; Secure; SameSite=Strict"),
        ],
    )
    respx.delete("http://seerr/api/v1/request/2").respond(
        status_code=403,
        json={"status": 403, "error": "invalid csrf token"},
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="unexpected status 403") as exc_info:
            await client.delete_request(2)
    finally:
        await client.close()

    assert not isinstance(exc_info.value, AuthenticationError)


@pytest.mark.asyncio
@respx.mock
async def test_seerr_ping_uses_authenticated_endpoint_and_checks_csrf_cookies() -> None:
    ping_route = respx.get("http://seerr/api/v1/auth/me").respond(
        json={"id": 1},
        headers=[
            ("set-cookie", "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"),
            ("set-cookie", "_csrf=test-cookie; Path=/; HttpOnly; Secure; SameSite=Strict"),
        ],
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        await client.ping()
    finally:
        await client.close()

    assert ping_route.called
    assert ping_route.calls[0].request.headers["X-Api-Key"] == "key"


@pytest.mark.asyncio
@respx.mock
async def test_seerr_ping_rejects_incomplete_csrf_cookie_pair() -> None:
    respx.get("http://seerr/api/v1/auth/me").respond(
        json={"id": 1},
        headers={"set-cookie": "XSRF-TOKEN=test-xsrf-token; Path=/; Secure; SameSite=Strict"},
    )

    client = SeerrClient(base_url="http://seerr/api/v1", api_key="key", timeout_seconds=5)
    try:
        with pytest.raises(ExternalServiceError, match="_csrf missing"):
            await client.ping()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_client_accepts_no_content_login_response() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(status_code=204)
    respx.get("http://qbt/api/v2/app/version").respond(text="v5.2.1")

    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        await client.ping()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_client_marks_absent_hashes() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[{"hash": "A" * 40, "name": "Example release", "content_path": "/downloads/Example release"}]
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)

    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        results = await client.delete_hashes(["A" * 40, "B" * 40], delete_files=True)
    finally:
        await client.close()

    assert delete_route.called
    assert [(result.hash_value, result.existed) for result in results] == [("A" * 40, True), ("B" * 40, False)]
    assert results[0].torrent_name == "Example release"
    assert results[0].content_path == "/downloads/Example release"
    assert results[0].download_directory is None
    assert results[0].delete_files is True
    assert results[1].torrent_name is None
    assert results[1].content_path is None
    assert results[1].download_directory is None
    assert results[1].delete_files is None


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_dry_run_reports_metadata_without_removing_the_torrent() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[{"hash": "A" * 40, "name": "Preview release", "content_path": "/downloads/Preview release"}]
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)

    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = (await client.delete_hashes(["A" * 40], delete_files=True, dry_run=True))[0]
    finally:
        await client.close()

    assert delete_route.called is False
    assert result.torrent_name == "Preview release"
    assert result.content_path == "/downloads/Preview release"
    assert result.download_directory is None
    assert result.delete_files is True


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_bounds_and_validates_untrusted_removal_metadata() -> None:
    name = "n" * 200
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[
            {
                "hash": "AA",
                "name": f"\t{name}\x00",
                "content_path": "/downloads//Preview release/",
            },
            {
                "hash": "BB",
                "name": "https://untrusted.example/release",
                "content_path": "https://untrusted.example/release",
            },
        ]
    )
    respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)

    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        results = await client.delete_hashes(["AA", "BB"], delete_files=False)
    finally:
        await client.close()

    assert results[0].torrent_name == name[:160]
    assert results[0].content_path == "/downloads//Preview release/"
    assert results[1].torrent_name is None
    assert results[1].content_path is None


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_client_supports_stateless_api_key_authentication() -> None:
    version_route = respx.get(
        "http://qbt/api/v2/app/version",
        headers={"Authorization": "Bearer qbt_test_key"},
    ).respond(text="v5.2.1")
    login_route = respx.post("http://qbt/api/v2/auth/login").respond(text="should not be called")

    client = QbittorrentClient(base_url="http://qbt", api_key="qbt_test_key", timeout_seconds=5)
    try:
        version = await client.get_version()
    finally:
        await client.close()

    assert version == "v5.2.1"
    assert version_route.called
    assert login_route.called is False


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_client_maps_hybrid_hashes_to_one_policy_checked_removal() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[
            {
                "hash": "A" * 40,
                "infohash_v1": "A" * 40,
                "infohash_v2": "B" * 64,
                "ratio": 2.0,
                "seeding_time": 7_200,
                "content_path": "/downloads/hybrid/Release",
            }
        ]
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)

    client = QbittorrentClient(
        base_url="http://qbt",
        username="user",
        password="pass",
        timeout_seconds=5,
        seeding_policy=TorrentRemovalPolicy.DEFER,
        min_seed_ratio=1.5,
        min_seed_time_minutes=60,
    )
    try:
        results = await client.delete_hashes(["a" * 40, "b" * 64], delete_files=True)
    finally:
        await client.close()

    assert delete_route.calls[0].request.content == (b"hashes=" + b"A" * 40 + b"&deleteFiles=true")
    assert [(result.hash_value, result.existed, result.skip_reason) for result in results] == [
        ("A" * 40, True, None),
        ("B" * 64, True, None),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_content_inventory_rejects_missing_scope() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(json=[{"hash": "AA"}])
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        inventory = await client.list_content_inventory()
    finally:
        await client.close()
    assert inventory.scopes == ()
    assert inventory.failures[0].code == "invalid_content_scope"


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_standalone_delete_blocks_shared_content_scope() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[
            {
                "hash": "A" * 40,
                "infohash_v1": "A" * 40,
                "infohash_v2": "B" * 64,
                "name": "Target",
                "content_path": "/srv/data/torrents/Movie",
            },
            {"hash": "B" * 40, "name": "Other", "content_path": "/srv/data/torrents/Movie"},
        ]
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = (await client.delete_hashes(["B" * 64], delete_files=True))[0]
    finally:
        await client.close()
    assert delete_route.called is False
    assert result.skip_reason == "shared_path"
    assert result.delete_files is False


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_standalone_delete_blocks_stale_inventory_target() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[{"hash": "A" * 40, "name": "Target", "content_path": "/srv/data/torrents/Movie"}],
            ),
            httpx.Response(200, json=[]),
        ]
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = (await client.delete_hashes(["A" * 40], delete_files=True))[0]
    finally:
        await client.close()
    assert delete_route.called is False
    assert result.skip_reason == "ownership_unverifiable"
    assert result.delete_files is False


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("version", "action", "initial_stopped", "endpoint"),
    [
        ("v5.2.3", DownloadControlAction.PAUSE, False, "stop"),
        ("v5.2.3", DownloadControlAction.RESUME, True, "start"),
        ("v4.6.7", DownloadControlAction.PAUSE, False, "pause"),
        ("v4.6.7", DownloadControlAction.RESUME, True, "resume"),
    ],
)
async def test_qbittorrent_control_protocol_matrix(
    version: str, action: DownloadControlAction, initial_stopped: bool, endpoint: str
) -> None:
    info_hash = "C" * 40
    stopped = initial_stopped
    stale_reads = 0

    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/app/version").respond(text=version)

    def info_handler(_: httpx.Request) -> httpx.Response:
        nonlocal stale_reads
        visible_stopped = not stopped if stale_reads else stopped
        stale_reads = max(0, stale_reads - 1)
        return httpx.Response(
            200,
            json=[
                {
                    "hash": info_hash,
                    "name": "/private/path",
                    "state": "pausedDL" if visible_stopped else "downloading",
                    "progress": 0.5,
                    "tracker": "https://tracker.example/announce",
                    "eta": 8640001,
                }
            ],
        )

    route = respx.get("http://qbt/api/v2/torrents/info").mock(side_effect=info_handler)

    def control_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stale_reads, stopped
        assert request.content == f"hashes={info_hash}".encode()
        stopped = action is DownloadControlAction.PAUSE
        stale_reads = 1
        return httpx.Response(200)

    controls = {
        name: respx.post(f"http://qbt/api/v2/torrents/{name}").mock(side_effect=control_handler)
        for name in ("stop", "start", "pause", "resume")
    }
    delete = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        listing = await client.list_torrents()
        result = await client.control_torrent(info_hash, action=action)
    finally:
        await client.close()

    assert listing.torrents[0].display_name is None
    assert listing.torrents[0].tracker_summary == "tracker.example"
    assert listing.torrents[0].eta_seconds is None
    assert result.outcome is DownloadControlOutcome.APPLIED
    assert result.after is not None and result.after.state is (
        TorrentState.STOPPED if action is DownloadControlAction.PAUSE else TorrentState.DOWNLOADING
    )
    assert controls[endpoint].call_count == 1
    assert sum(route.call_count for route in controls.values()) == 1
    assert delete.call_count == 0
    assert route.call_count >= 3


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("version", ["unknown", "v3.3.0"])
async def test_qbittorrent_unknown_version_fails_closed_without_control_mutation(version: str) -> None:
    info_hash = "F" * 40
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(json=[{"hash": info_hash, "state": "downloading"}])
    respx.get("http://qbt/api/v2/app/version").respond(text=version)
    stop = respx.post("http://qbt/api/v2/torrents/stop").respond(status_code=200)
    legacy = respx.post("http://qbt/api/v2/torrents/pause").respond(status_code=200)
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = await client.control_torrent(info_hash, action=DownloadControlAction.PAUSE)
    finally:
        await client.close()

    assert result.outcome is DownloadControlOutcome.UNKNOWN
    assert result.code == "unsupported_client_version"
    assert not stop.called and not legacy.called


@pytest.mark.asyncio
async def test_null_downloader_read_and_control_are_safe_without_configuration() -> None:
    client = NullDownloaderClient()

    listing = await client.list_torrents()
    result = await client.control_torrent("not-a-hash", action=DownloadControlAction.PAUSE)

    assert listing.torrents == () and listing.failures == ()
    assert result.outcome is DownloadControlOutcome.UNKNOWN
    assert result.info_hash == ""
    assert result.code == "not_configured"


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("action", "state"),
    [(DownloadControlAction.PAUSE, "pausedDL"), (DownloadControlAction.RESUME, "downloading")],
)
async def test_qbittorrent_already_in_desired_state_issues_no_control(
    action: DownloadControlAction, state: str
) -> None:
    info_hash = "A" * 40
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(json=[{"hash": info_hash, "state": state}])
    controls = [
        respx.post(f"http://qbt/api/v2/torrents/{name}").respond(status_code=200)
        for name in ("stop", "start", "pause", "resume", "delete")
    ]
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = await client.control_torrent(info_hash, action=action)
    finally:
        await client.close()

    assert result.outcome is DownloadControlOutcome.ALREADY_IN_DESIRED_STATE
    assert all(route.call_count == 0 for route in controls)


@pytest.mark.asyncio
@respx.mock
async def test_qbittorrent_queued_states_are_not_misclassified_as_seeding_or_downloading() -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[
            {"hash": "B" * 40, "state": "queuedUP"},
            {"hash": "C" * 40, "state": "queuedDL"},
        ]
    )
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        listing = await client.list_torrents()
    finally:
        await client.close()

    assert [torrent.state for torrent in listing.torrents] == [TorrentState.QUEUED, TorrentState.QUEUED]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("other_path", "expected_reason"),
    [
        (r"G:\Downloads\Other\Movie.mkv", None),
        (r"g:\downloads\MOVIE\movie.mkv", "shared_path"),
        (r"H:\Downloads\Other\Movie.mkv", "ownership_unverifiable"),
        ("/downloads/Other/Movie.mkv", "ownership_unverifiable"),
        (r"G:\Downloads\..\Other\Movie.mkv", "ownership_unverifiable"),
        (r"G:\Downloads\MOVIE~1\movie.mkv", "ownership_unverifiable"),
        (r"G:\Downloads\Other\Movie.mkv:stream", "ownership_unverifiable"),
        (r"\\server\share\Movie.mkv", "ownership_unverifiable"),
    ],
)
async def test_qbittorrent_windows_ownership_preview(
    other_path: str,
    expected_reason: str | None,
) -> None:
    respx.post("http://qbt/api/v2/auth/login").respond(text="Ok.")
    respx.get("http://qbt/api/v2/torrents/info").respond(
        json=[
            {"hash": "A" * 40, "name": "Target", "content_path": r"G:\Downloads\Movie"},
            {"hash": "B" * 40, "name": "Other", "content_path": other_path},
        ],
    )
    delete_route = respx.post("http://qbt/api/v2/torrents/delete").respond(status_code=200)
    client = QbittorrentClient(base_url="http://qbt", username="user", password="pass", timeout_seconds=5)
    try:
        result = (await client.delete_hashes(["A" * 40], delete_files=True, dry_run=True))[0]
    finally:
        await client.close()
    assert not delete_route.called
    assert result.skip_reason == expected_reason
    assert result.delete_files is (expected_reason is None)


@pytest.mark.asyncio
@respx.mock
async def test_jellyfin_targeted_lookup_accepts_equivalent_uuid_spelling() -> None:
    requested_id = "70d6e5ba-3694-55f6-d993-d07d615671c1"
    respx.get("http://jellyfin/Items").respond(
        json={
            "Items": [{"Id": requested_id.replace("-", ""), "Type": "Series", "ProviderIds": {"Tvdb": "100"}}],
            "TotalRecordCount": 1,
        },
    )
    client = JellyfinServerClient(base_url="http://jellyfin", api_key="key", timeout_seconds=5)
    try:
        items = await client.find_items(ids=[requested_id], include_types=["Series"])
    finally:
        await client.close()
    assert [(item.id, item.tvdb_id) for item in items] == [(requested_id, 100)]


@pytest.mark.asyncio
@respx.mock
async def test_radarr_movie_file_inventory_is_scoped_to_the_requested_movie() -> None:
    route = respx.get("http://radarr/api/v3/moviefile").mock(
        side_effect=[
            httpx.Response(200, json=[{"movieId": 7, "path": "/nfs/imported/Film/Film.mkv"}]),
            httpx.Response(200, json=[{"movieId": 8, "path": "/nfs/imported/Other/Other.mkv"}]),
        ]
    )
    client = RadarrClient(base_url="http://radarr/api/v3", api_key="key", timeout_seconds=5)
    try:
        assert await client.list_movie_file_paths(7) == ("/nfs/imported/Film/Film.mkv",)
        assert route.calls[0].request.url.params["movieId"] == "7"
        with pytest.raises(ExternalServiceError, match="unverified movie file data"):
            await client.list_movie_file_paths(7)
    finally:
        await client.close()
