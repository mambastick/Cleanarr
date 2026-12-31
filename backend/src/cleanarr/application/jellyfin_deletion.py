"""Jellyfin deletion acknowledgement, catalogue observation and webhook correlation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal, Protocol
from uuid import UUID

from cleanarr.application.deletion_models import ProcessingResultResponse
from cleanarr.domain import (
    ActionResult,
    ActionStatus,
    FailureReason,
    ItemType,
    JellyfinItem,
    MediaDeletionEvent,
    OverallStatus,
    ProcessingResult,
)
from cleanarr.domain.errors import JellyfinDeleteResponseLost

_logger = logging.getLogger("cleanarr")
_CATALOGUE_ACTION = "check_jellyfin_catalogue"
_LOOKUP_TIMEOUT_SECONDS = 5
_RECHECK_DELAYS_SECONDS = (0, 0.5, 1.5)
_WEBHOOK_WINDOW = timedelta(minutes=5)
CatalogueState = Literal["absent", "present", "unverified"]


class JellyfinDeletionPort(Protocol):
    async def list_items(self, *, include_types: list[str]) -> Sequence[JellyfinItem]: ...

    async def find_items(self, *, ids: Sequence[str]) -> Sequence[JellyfinItem]: ...

    async def get_server_id(self) -> str | None: ...

    async def delete_item(self, item_id: str) -> None: ...

    async def report_media_updated(self, path: str) -> None: ...


def _uuid_key(value: object) -> str | None:
    if not isinstance(value, str) or len(value) not in {32, 36}:
        return None
    try:
        return UUID(value).hex
    except ValueError:
        return None


async def jellyfin_server_id(client: JellyfinDeletionPort) -> str | None:
    """Correlation is optional when the server cannot provide its identity."""
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
            return _uuid_key(await client.get_server_id())
    except Exception:  # noqa: BLE001 - unavailable identity cannot authorize webhook suppression
        return None


def planned_catalogue_check(item_id: str, *, blocked: bool) -> ActionResult:
    return ActionResult(
        system="jellyfin",
        action=_CATALOGUE_ACTION,
        status=ActionStatus.SKIPPED if blocked else ActionStatus.DRY_RUN,
        reason=FailureReason.DOWNSTREAM_ERROR if blocked else None,
        message=(
            "Skipped the Jellyfin catalogue check because downstream cleanup is blocked."
            if blocked
            else "Would check the Jellyfin catalogue after Arr cleanup without asking Jellyfin to delete files."
        ),
        details={"jellyfin_item_id": item_id, "scope": "catalogue_only"},
    )


async def observe_arr_catalogue(
    client: JellyfinDeletionPort,
    item_id: str,
    item_type: ItemType,
    correlation_id: str,
    *,
    server_id: str | None,
    started_at: datetime,
) -> ActionResult:
    started = monotonic()
    state = await _observe_catalogue(client, item_id, item_type, correlation_id, server_id)
    details = {
        "jellyfin_item_id": item_id,
        "scope": "catalogue_only",
        "catalogue_state": state,
        **_phase_details(started=started, server_id=server_id),
    }
    if state == "absent":
        return ActionResult(
            system="jellyfin",
            action=_CATALOGUE_ACTION,
            status=ActionStatus.ALREADY_ABSENT,
            message="The selected item is absent from the Jellyfin catalogue.",
            details={**details, **_correlation_window(started_at, server_id)},
        )
    return ActionResult(
        system="jellyfin",
        action=_CATALOGUE_ACTION,
        status=ActionStatus.SKIPPED,
        reason=(
            FailureReason.JELLYFIN_CATALOGUE_PENDING
            if state == "present"
            else FailureReason.JELLYFIN_CATALOGUE_UNVERIFIED
        ),
        message=(
            "Jellyfin still lists this item. Its catalogue updates on a library scan."
            if state == "present"
            else "The Jellyfin catalogue could not be checked."
        ),
        details=details,
    )


async def delete_jellyfin_only(
    client: JellyfinDeletionPort,
    item_id: str,
    correlation_id: str,
) -> ActionResult:
    server_id = await jellyfin_server_id(client)
    started_at = datetime.now(UTC)
    started = monotonic()
    details: dict[str, object] = {"jellyfin_item_id": item_id, "scope": "jellyfin_only"}
    exception: str | None = None
    try:
        await client.delete_item(item_id)
    except JellyfinDeleteResponseLost as exc:
        outcome = exc.outcome
        exception = type(exc.__cause__ or exc).__name__
        if exc.status_code is not None:
            details["delete_http_status"] = exc.status_code
    except Exception as exc:  # noqa: BLE001 - downstream failure is persisted for review
        outcome = "error"
        exception = type(exc).__name__
    else:
        outcome = "acknowledged"

    details.update(_phase_details(started=started, server_id=server_id), delete_outcome=outcome)
    if exception is not None:
        details["delete_exception"] = exception
    _log_phase("delete", correlation_id, server_id, item_id, started, outcome, exception=exception)
    if outcome == "acknowledged":
        return ActionResult(
            system="jellyfin",
            action="delete_item",
            status=ActionStatus.DELETED,
            message="Removed the selected movie from Jellyfin.",
            details={**details, **_correlation_window(started_at, server_id)},
        )
    if outcome == "error":
        return ActionResult(
            system="jellyfin",
            action="delete_item",
            status=ActionStatus.FAILED,
            message="Could not remove the selected item from Jellyfin.",
            reason=FailureReason.DOWNSTREAM_ERROR,
            details=details,
        )

    verification_started = monotonic()
    state: CatalogueState = "unverified"
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
            for delay in _RECHECK_DELAYS_SECONDS:
                if delay:
                    await asyncio.sleep(delay)
                state = await _observe_catalogue(client, item_id, ItemType.MOVIE, correlation_id, server_id)
                if state == "absent":
                    break
    except TimeoutError:
        state = "unverified"

    details.update(catalogue_state=state, verification_elapsed_ms=_elapsed_ms(verification_started))
    _log_phase("reconcile_delete", correlation_id, server_id, item_id, verification_started, state)
    if state == "absent":
        return ActionResult(
            system="jellyfin",
            action="delete_item",
            status=ActionStatus.ALREADY_ABSENT,
            reason=FailureReason.JELLYFIN_ABSENT_AFTER_RESPONSE_LOSS,
            message="The delete response was lost. A catalogue check confirmed the selected item is absent.",
            details={**details, **_correlation_window(started_at, server_id)},
        )
    return ActionResult(
        system="jellyfin",
        action="delete_item",
        status=ActionStatus.FAILED,
        reason=FailureReason.JELLYFIN_DELETE_OUTCOME_UNKNOWN,
        message="The delete response was lost and Jellyfin item absence could not be confirmed.",
        details=details,
    )


async def _observe_catalogue(
    client: JellyfinDeletionPort,
    item_id: str,
    item_type: ItemType,
    correlation_id: str,
    server_id: str | None,
) -> CatalogueState:
    started = monotonic()
    state: CatalogueState = "unverified"
    exception: str | None = None
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
            items = await client.find_items(ids=(item_id,))
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes, bytearray)):
            if len(items) == 0:
                state = "absent"
            elif len(items) == 1 and isinstance(items[0], JellyfinItem):
                item = items[0]
                if item.id == item_id and item.type == item_type.value:
                    state = "present"
    except Exception as exc:  # noqa: BLE001 - an incomplete lookup is never evidence of absence
        exception = type(exc).__name__
    _log_phase("read_catalogue", correlation_id, server_id, item_id, started, state, exception=exception)
    return state


def _elapsed_ms(started: float) -> int:
    return round((monotonic() - started) * 1000)


def _phase_details(*, started: float, server_id: str | None) -> dict[str, object]:
    return {"elapsed_ms": _elapsed_ms(started), "jellyfin_server_id": server_id}


def _log_phase(
    phase: str,
    correlation_id: str,
    server_id: str | None,
    item_id: str,
    started: float,
    outcome: str,
    *,
    exception: str | None = None,
) -> None:
    _logger.info(
        "Jellyfin deletion phase=%s correlation_id=%s server_id=%s item_id=%s elapsed_ms=%s outcome=%s exception=%s",
        phase,
        correlation_id,
        server_id,
        _uuid_key(item_id),
        _elapsed_ms(started),
        outcome,
        exception,
    )


def _correlation_window(started_at: datetime, server_id: str | None) -> dict[str, str]:
    if server_id is None:
        return {}
    return {"operation_started_at": started_at.isoformat(), "catalogue_observed_at": datetime.now(UTC).isoformat()}


async def correlate_manual_jellyfin_webhook(
    event: MediaDeletionEvent,
    recent_results: Callable[[], Awaitable[Sequence[ProcessingResultResponse]]],
) -> ProcessingResult | None:
    """Reuse a confirmed manual outcome without recording a second cascade."""
    occurred_at = _webhook_echo_time(event)
    if occurred_at is None:
        return None
    for prior in await recent_results():
        if prior.correlation_id and _matches_manual_jellyfin_result(event, occurred_at, prior):
            return ProcessingResult(
                event=event,
                status=OverallStatus.SUCCESS,
                actions=(
                    ActionResult(
                        system="jellyfin",
                        action="correlate_manual_deletion",
                        status=ActionStatus.ALREADY_ABSENT,
                        message="Matched a confirmed manual cleanup.",
                    ),
                ),
                correlation_id=prior.correlation_id,
            )
    return None


def _webhook_echo_time(event: MediaDeletionEvent) -> datetime | None:
    occurred_at = event.occurred_at
    if (
        not event.is_item_deleted
        or _uuid_key(event.jellyfin_server_id) is None
        or _uuid_key(event.item_id) is None
        or occurred_at is None
        or occurred_at.utcoffset() is None
    ):
        return None
    now = datetime.now(UTC)
    return occurred_at if now - _WEBHOOK_WINDOW <= occurred_at <= now else None


def _matches_manual_jellyfin_result(
    event: MediaDeletionEvent, occurred_at: datetime, result: ProcessingResultResponse
) -> bool:
    if not result.item_id.startswith("manual:") or result.item_type is not event.item_type:
        return False
    for action in result.actions:
        details = action.details
        if (
            action.system != "jellyfin"
            or action.action not in {"delete_item", _CATALOGUE_ACTION}
            or action.status not in {ActionStatus.DELETED, ActionStatus.ALREADY_ABSENT}
            or details.get("jellyfin_server_id") != _uuid_key(event.jellyfin_server_id)
            or _uuid_key(details.get("jellyfin_item_id")) != _uuid_key(event.item_id)
        ):
            continue
        started_at = details.get("operation_started_at")
        observed_at = details.get("catalogue_observed_at")
        if isinstance(started_at, str) and isinstance(observed_at, str):
            try:
                # The notifier can publish shortly after the API response.
                if (
                    datetime.fromisoformat(started_at)
                    <= occurred_at
                    <= datetime.fromisoformat(observed_at) + timedelta(seconds=10)
                ):
                    return True
            except (ValueError, TypeError):
                continue
    return False
