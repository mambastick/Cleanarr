"""Application service entrypoint."""

from __future__ import annotations

import logging
from dataclasses import replace

from cleanarr.application.ports import JellyfinServerClientPort
from cleanarr.application.results import ActionCollector
from cleanarr.application.strategies import DeletionStrategyFactory
from cleanarr.domain import (
    ActionStatus,
    AuthenticationError,
    ExternalServiceError,
    FailureReason,
    ItemType,
    JellyfinItem,
    MediaDeletionEvent,
    MediaFingerprint,
    OverallStatus,
    ProcessingResult,
)
from cleanarr.redaction import redact_sensitive_text

_logger = logging.getLogger(__name__)


class CascadeDeletionService:
    """Coordinate webhook processing and deletion strategies."""

    def __init__(
        self,
        strategy_factory: DeletionStrategyFactory,
        jellyfin: JellyfinServerClientPort | None = None,
    ) -> None:
        self._strategy_factory = strategy_factory
        self._jellyfin = jellyfin

    async def process(self, event: MediaDeletionEvent) -> ProcessingResult:
        if not event.is_item_deleted:
            collector = ActionCollector(event)
            collector.add(
                "webhook",
                "filter_notification",
                ActionStatus.IGNORED,
                f"NotificationType {event.notification_type} is not handled.",
                reason=FailureReason.UNSUPPORTED_EVENT,
            )
            result = collector.build()
            return ProcessingResult(
                event=result.event,
                status=OverallStatus.IGNORED,
                actions=result.actions,
                correlation_id=result.correlation_id,
            )

        partial_series = event.item_type in {ItemType.SEASON, ItemType.EPISODE}
        recover_episode_season = (
            event.item_type is ItemType.EPISODE
            and event.season_number is None
            and event.episode_end_number in {None, event.episode_number}
            and event.fingerprint.tvdb_id is not None
            and event.fingerprint.tvdb_id > 0
        )
        if partial_series and (
            (event.season_number is None and not recover_episode_season)
            or (event.season_number is not None and event.season_number < 0)
            or (event.item_type is ItemType.EPISODE and (event.episode_number is None or event.episode_number < 0))
        ):
            collector = ActionCollector(event)
            collector.add(
                "webhook",
                "verify_event_scope",
                ActionStatus.SKIPPED,
                "Jellyfin did not supply a valid season or episode number. No cleanup was performed.",
                reason=FailureReason.SOURCE_SCOPE_INCOMPLETE,
            )
            return collector.build()

        source_guard_result = await self._confirm_source_absent(event)
        if source_guard_result is not None:
            return source_guard_result

        strategy_event = event
        if partial_series:
            fingerprint = await self._series_fingerprint(event.series_id) if event.series_id != event.item_id else None
            if fingerprint is None:
                collector = ActionCollector(event)
                collector.add(
                    "jellyfin",
                    "verify_source_parent",
                    ActionStatus.SKIPPED,
                    "Could not resolve the parent series in Jellyfin. No cleanup was performed.",
                    reason=FailureReason.SOURCE_PARENT_UNVERIFIABLE,
                )
                return collector.build()
            strategy_event = replace(
                event,
                fingerprint=fingerprint,
                source_episode_tvdb_id=event.fingerprint.tvdb_id if recover_episode_season else None,
            )

        strategy = self._strategy_factory.for_item_type(event.item_type)
        try:
            result = await strategy.handle(strategy_event)
            return replace(result, event=event) if partial_series else result
        except ExternalServiceError as exc:
            collector = ActionCollector(event)
            collector.add(
                exc.system,
                "process_event",
                ActionStatus.FAILED,
                exc.message,
                reason=(
                    FailureReason.AUTHENTICATION_FAILED
                    if isinstance(exc, AuthenticationError)
                    else FailureReason.DOWNSTREAM_ERROR
                ),
            )
            result = collector.build()
            return ProcessingResult(
                event=result.event,
                status=OverallStatus.PARTIAL_FAILURE,
                actions=result.actions,
                correlation_id=result.correlation_id,
            )

    async def _series_fingerprint(self, series_id: str | None) -> MediaFingerprint | None:
        if not series_id or self._jellyfin is None:
            return None
        try:
            items = await self._jellyfin.find_items(ids=[series_id], include_types=[ItemType.SERIES.value])
        except ExternalServiceError as exc:
            _logger.warning("Jellyfin parent series lookup failed: %s", redact_sensitive_text(exc.message))
            return None
        if len(items) != 1 or items[0].id != series_id or items[0].type != ItemType.SERIES:
            return None
        parent = items[0]
        if not (parent.tvdb_id or parent.tmdb_id or parent.imdb_id):
            return None
        return MediaFingerprint(tvdb_id=parent.tvdb_id, tmdb_id=parent.tmdb_id, imdb_id=parent.imdb_id)

    async def _confirm_source_absent(self, event: MediaDeletionEvent) -> ProcessingResult | None:
        """Fail closed unless Jellyfin verifies the source item is absent."""

        if self._jellyfin is None:
            return self._source_unverifiable(event, "Jellyfin is not configured; source absence cannot be verified.")

        lookup_stage = "item_id"
        try:
            items = await self._jellyfin.find_items(
                ids=[event.item_id],
                include_types=[event.item_type.value],
            )
            if not any(self._matches_event(event, item) for item in items):
                provider_ids = self._provider_ids(event)
                if provider_ids:
                    lookup_stage = "provider_catalogue"
                    items = await self._jellyfin.find_items(
                        provider_ids=provider_ids,
                        include_types=[event.item_type.value],
                    )
                    if items and not any(self._matches_event(event, item) for item in items):
                        return self._source_unverifiable(
                            event,
                            "Jellyfin returned provider lookup data that did not match the deletion event.",
                            lookup_stage=lookup_stage,
                        )
        except Exception as exc:  # noqa: BLE001
            return self._source_unverifiable(
                event,
                "Could not confirm that the item is absent from Jellyfin; cascade deletion was blocked.",
                lookup_stage=lookup_stage,
                error_type=type(exc).__name__,
                error=redact_sensitive_text(exc.message) if isinstance(exc, ExternalServiceError) else None,
            )

        current_item = next((item for item in items if self._matches_event(event, item)), None)
        if current_item is None:
            return None

        collector = ActionCollector(event)
        collector.add(
            "jellyfin",
            "confirm_deletion",
            ActionStatus.IGNORED,
            "A matching item is still present in Jellyfin; cascade deletion was blocked as a possible move or rescan.",
            reason=FailureReason.SOURCE_STILL_PRESENT,
            jellyfin_item_id=current_item.id,
            jellyfin_item_name=current_item.name,
        )
        result = collector.build()
        return ProcessingResult(
            event=result.event,
            status=OverallStatus.IGNORED,
            actions=result.actions,
            correlation_id=result.correlation_id,
        )

    @staticmethod
    def _provider_ids(event: MediaDeletionEvent) -> tuple[str, ...]:
        fingerprint = event.fingerprint
        provider_ids: list[str] = []
        if fingerprint.tvdb_id is not None:
            provider_ids.append(f"tvdb.{fingerprint.tvdb_id}")
        if fingerprint.tmdb_id is not None:
            provider_ids.append(f"tmdb.{fingerprint.tmdb_id}")
        if fingerprint.imdb_id:
            provider_ids.append(f"imdb.{fingerprint.imdb_id.casefold()}")
        return tuple(provider_ids)

    @staticmethod
    def _source_unverifiable(
        event: MediaDeletionEvent,
        message: str,
        **details: object,
    ) -> ProcessingResult:
        collector = ActionCollector(event)
        _logger.warning(
            "%s Lookup stage: %s. Error: %s.",
            message,
            details.get("lookup_stage", "configuration"),
            details.get("error") or details.get("error_type", "none"),
            extra={"system": "jellyfin", "action": "confirm_deletion", "correlation_id": collector.correlation_id},
        )
        collector.add(
            "jellyfin",
            "confirm_deletion",
            ActionStatus.FAILED,
            message,
            reason=FailureReason.SOURCE_UNVERIFIABLE,
            **details,
        )
        result = collector.build()
        return ProcessingResult(
            event=result.event,
            status=OverallStatus.PARTIAL_FAILURE,
            actions=result.actions,
            correlation_id=result.correlation_id,
        )

    @staticmethod
    def _matches_event(event: MediaDeletionEvent, item: JellyfinItem) -> bool:
        if item.id == event.item_id:
            return True

        fingerprint = event.fingerprint
        if fingerprint.tvdb_id is not None and item.tvdb_id == fingerprint.tvdb_id:
            return True
        if fingerprint.tmdb_id is not None and item.tmdb_id == fingerprint.tmdb_id:
            return True
        if fingerprint.imdb_id and item.imdb_id:
            return fingerprint.imdb_id.casefold() == item.imdb_id.casefold()
        return False
