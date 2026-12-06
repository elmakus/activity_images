"""Calendar-to-image adapter using Home Assistant's native calendar.get_events action.

No dependency on Home Tasks or calendar-card internals. Selection and generation
are opt-in; the adapter polls upcoming events and watches state changes.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CALENDAR_BINDINGS,
    CALENDAR_SCAN_MINUTES,
    CONF_CALENDARS,
    CONF_LOOKAHEAD_DAYS,
    DEFAULT_LOOKAHEAD_DAYS,
    DOMAIN,
    MAX_TRACKED_TITLES,
)
from .engine import GenerationSuppressed
from .image_cache import ActivityImageCache, MappingConflict, normalize_title
from .image_queue import ActivityImageQueue, CalendarSource
from .settings_schema import calendar_auto_ids
from .storage import async_drain, async_save_verified

if TYPE_CHECKING:
    from homeassistant.core import State

_LOGGER = logging.getLogger(__name__)
_RETRY_DELAYS = (5, 15, 30)
_CALENDAR_FETCH_TIMEOUT = 10.0
_FALLBACK_ICON = "mdi:calendar-outline"
_REGEX_META = re.compile(r"[.*+?^${}()|\[\]\\]")


def escape_event_title(title: str) -> str:
    """Escape only JavaScript RegExp special characters (including backslash)."""
    return _REGEX_META.sub(lambda match: "\\" + match.group(0), title)


def event_summary(event: object) -> tuple[str, str] | None:
    """Return untouched summary and display title; reject malformed live input."""
    if not isinstance(event, dict):
        raise ValueError("Invalid calendar event")
    if event.get("status") == "cancelled":
        return None
    raw = event.get("summary")
    if not isinstance(raw, str):
        raise ValueError("Invalid calendar event summary")
    title = raw.strip()
    if not title:
        return None
    if len(title) > 255 or len(raw) > 1024:
        raise ValueError("Invalid calendar event summary")
    return raw, title


class Occurrence(TypedDict):
    raw_summary: str
    start: NotRequired[str | None]
    end: NotRequired[str | None]


type BoundState = tuple[State, er.RegistryEntry | None]


class CalendarPresentation(TypedDict):
    titles: list[str]
    occurrences: list[Occurrence]
    last_ok: str | None
    last_error: str | None
    identity: str | None
    state: NotRequired[BoundState]
    verified: NotRequired[bool]


def _limit_display(rows: dict[str, CalendarPresentation]) -> bool:
    """Fit validated events first; return whether those alone exceeded the bound."""
    kept: set[str] = set()
    overflow = False
    for row in sorted(rows.values(), key=lambda r: not r.get("verified", False)):
        # Legacy snapshots can have resolution titles without any raw events.
        raws = [event["raw_summary"] for event in row["occurrences"]] or row["titles"]
        for raw in raws:
            if len(kept) < MAX_TRACKED_TITLES:
                kept.add(raw)
            elif raw not in kept and row.get("verified"):
                overflow = True
        row["titles"] = list(dict.fromkeys(raw.strip() for raw in raws if raw in kept))
        row["occurrences"] = [event for event in row["occurrences"] if event["raw_summary"] in kept]
    return overflow


class CalendarStatus(TypedDict):
    calendars: list[str]
    tracked_titles: int
    images: int
    last_scan: str | None
    error: str | None
    ignore_error: str | None
    automatic_generation: bool
    complete: bool
    stale: bool


class IgnoreData(TypedDict):
    titles: list[str]
    revision: int


class IgnoreResult(TypedDict):
    revision: int
    ignored: bool


type CalendarConfig = tuple[tuple[str, ...], int]
# The additive legacy snapshot has dynamic calendar entity IDs alongside metadata.
type CalendarSnapshot = dict[str, list[str] | dict[str, list[Occurrence]] | dict[str, str | None] | int]


class ActivityCalendarAdapter:
    """Keep a bounded, reactive map from future event summaries to image URLs."""

    def __init__(
        self,
        hass: HomeAssistant,
        cache: ActivityImageCache,
        queue: ActivityImageQueue,
        settings: Mapping[str, object],
    ) -> None:
        self.hass = hass
        self.cache = cache
        self.queue = queue
        self.settings = settings
        self.calendars: tuple[str, ...] = tuple(cast(Iterable[str], settings.get(CONF_CALENDARS) or ()))
        self.lookahead_days = int(cast(int, settings.get(CONF_LOOKAHEAD_DAYS, DEFAULT_LOOKAHEAD_DAYS)))
        self.auto_calendars = calendar_auto_ids(settings)
        self.auto_generate = bool(self.auto_calendars)
        self.calendar_titles: dict[str, list[str]] = {}
        self.raw_occurrences: dict[str, list[Occurrence]] = {}
        self.calendar_identities: dict[str, str | None] = {}
        # Presentation can contain stale, restored or truncated data. Only live
        # rows with a separately verified State object may authorize paid work.
        self._presentation: dict[str, CalendarPresentation] = {}
        self._dispatch_allowed = False
        self._fetch_tasks: set[asyncio.Task[object]] = set()
        self.ignored_titles: frozenset[str] = frozenset()
        self.ignore_revision = 0
        self._ignores_loaded = False
        self._ignore_error: str | None = None
        self._verified_config: CalendarConfig | None = None
        self._scan_in_progress = False
        self.queue.calendar_authorizer = self.async_authorize_generation
        self.images: dict[str, str] = {}
        self.last_scan: str | None = None
        self.last_error: str | None = None
        self.display_error: str | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._unsubscribers: list[Callable[[], None]] = []
        self._state_unsubscribe: Callable[[], None] | None = None
        self._lock = asyncio.Lock()
        self._scan_task: asyncio.Task[None] | None = None
        self._reconcile_task: asyncio.Task[None] | None = None
        self._snapshot_task: asyncio.Task[None] | None = None
        self._rescan_needed = False
        self._rescan_allow_generation = False
        self._generation_suppressed = 0
        self._demand_truncated = False
        self._reconcile_needed = False
        self._closed = False
        self._start_registered = False
        self._retry_cancel: Callable[[], None] | None = None
        self._retry_count = 0
        self._scan_unavailable = False
        self._store: Store[CalendarSnapshot] = Store(hass, 1, f"{DOMAIN}_calendar_snapshot", atomic_writes=True)
        self._ignore_store: Store[IgnoreData] = Store(hass, 1, f"{DOMAIN}_ignored_titles", atomic_writes=True)

    async def async_setup(self) -> None:
        async with self._lock:
            await self._try_load_ignores_locked()

    async def _try_load_ignores_locked(self) -> None:
        try:
            await self._load_ignores_locked()
        except (ValueError, OSError) as exc:
            message = f"Ignored-title storage unavailable; automatic generation is blocked: {exc}"
            if message != self._ignore_error:
                _LOGGER.error("%s", message)
            self._ignore_error = message

    async def _load_ignores_locked(self) -> None:
        if self._ignores_loaded:
            return
        data = await self._ignore_store.async_load()
        if data is not None:
            if (not isinstance(data, dict) or type(data.get("revision")) is not int
                    or data["revision"] < 0 or not isinstance(data.get("titles"), list)
                    or len(data["titles"]) > 512
                    or any(not isinstance(t, str) or not 1 <= len(t) <= 1024 for t in data["titles"])):
                raise ValueError("Invalid ignored-title storage; automatic generation is blocked")
            self.ignored_titles = frozenset(data["titles"])
            self.ignore_revision = data["revision"]
        self._ignores_loaded = True
        self._ignore_error = None

    async def async_ignore(self, raw_summary: str, ignored: bool, revision: int) -> IgnoreResult:
        """Persist exact HA summaries before acknowledging an authorization change."""
        if not isinstance(raw_summary, str) or not 1 <= len(raw_summary) <= 1024 or type(ignored) is not bool:
            raise ValueError("Invalid exact title")
        async with self._lock:
            await self._load_ignores_locked()
            if self._closed:
                raise ValueError("Activity Images is unloading")
            if type(revision) is not int or revision != self.ignore_revision:
                raise ValueError("Ignored titles changed elsewhere (revision conflict); refresh coverage before saving")
            titles = set(self.ignored_titles)
            titles.add(raw_summary) if ignored else titles.discard(raw_summary)
            if len(titles) > 512:
                raise ValueError("At most 512 exact ignored titles are supported")
            if titles != self.ignored_titles:
                next_revision = self.ignore_revision + 1
                snapshot: IgnoreData = {"titles": sorted(titles), "revision": next_revision}
                _, cancelled = await async_drain(async_save_verified(self.hass, self._ignore_store, snapshot))
                # No await between publishing the new policy and its acknowledgement.
                self.ignored_titles = frozenset(titles)
                self.ignore_revision = next_revision
                self._notify()
                if cancelled:
                    raise asyncio.CancelledError
            return {"revision": self.ignore_revision, "ignored": raw_summary in self.ignored_titles}

    def _current_config(self) -> CalendarConfig:
        return (tuple(cast(Iterable[str], self.settings.get(CONF_CALENDARS) or ())),
                int(cast(int, self.settings.get(CONF_LOOKAHEAD_DAYS, DEFAULT_LOOKAHEAD_DAYS))))

    def _policy_bindings(self) -> dict[str, str | None]:
        bindings = self.settings.get(CALENDAR_BINDINGS, {})
        return bindings if isinstance(bindings, dict) else {}

    def _bound_state(self, entity: str, bindings: dict[str, str | None]) -> BoundState | None:
        entry = er.async_get(self.hass).async_get(entity)
        if (entity not in bindings or bindings[entity] != (entry.id if entry else None)
                or (entry is not None and entry.disabled_by is not None)):
            return None
        state = self.hass.states.get(entity)
        return (state, entry) if state and state.state not in ("unknown", "unavailable") else None

    def _still_current(self, entity: str, before: BoundState | None) -> bool:
        current = self._bound_state(entity, self._policy_bindings())
        # HA replaces State and RegistryEntry on changes. Equal values after
        # recovery, including a disable/enable cycle, are not proof of continuity.
        return (before is not None and current is not None
                and before[0] is current[0] and before[1] is current[1])

    def invalidate_auto_sources(self, entities: set[str]) -> None:
        for entity in entities:
            if live := self._presentation.get(entity):
                live["verified"] = False

    def coverage_stale(self) -> bool:
        if (self._closed or self._scan_in_progress or self.last_error
                or self._verified_config != self._current_config() or not self.last_scan):
            return True
        scanned = datetime.fromisoformat(self.last_scan)
        if dt_util.now() - scanned > timedelta(minutes=CALENDAR_SCAN_MINUTES + 1):
            return True
        return any(self.display_stale(entity) for entity in self.calendars)

    def automatic_calendar_verified(self, entity: str) -> bool:
        """Require current independent live proof, never a restored display row."""
        if (self._closed or self.hass.state is not CoreState.running or not self._ignores_loaded
                or self._generation_suppressed or self._scan_in_progress
                or entity not in calendar_auto_ids(self.settings)):
            return False
        live = self._presentation.get(entity)
        return (live is not None and live.get("verified", False) and live["identity"] is not None
                and not self.display_stale(entity))

    def automatic_sources(self, title: str | None = None) -> list[CalendarSource]:
        """Read current authorization without taking calendar after generator/queue."""
        key = normalize_title(title) if title is not None else None
        sources: list[CalendarSource] = []
        for entity in self.calendars:
            if not self.automatic_calendar_verified(entity):
                continue
            live = self._presentation[entity]
            identity = live["identity"]
            if identity is None:
                continue
            raws = dict.fromkeys(event["raw_summary"] for event in live["occurrences"]
                                 if event["raw_summary"] not in self.ignored_titles
                                 and (key is None or normalize_title(event["raw_summary"]) == key))
            sources.extend({"calendar_entity_id": entity, "raw_summary": raw,
                            "calendar_registry_id": identity} for raw in raws)
        return sources

    async def _async_enqueue_verified_missing(self, images: dict[str, str], *, allow_generation: bool) -> None:
        if not allow_generation or self._generation_suppressed:
            return
        sources = self.automatic_sources()
        missing = list(dict.fromkeys(source["raw_summary"].strip() for source in sources
                                     if source["raw_summary"].strip() not in images))
        if missing:
            await self.queue.async_enqueue(missing, calendar_sources=self.automatic_sources)
        # A resolve-only scan (including a late join) cannot revive old pending work.
        self._dispatch_allowed = not self._generation_suppressed

    async def async_authorize_generation(self, title: str, sources: list[CalendarSource]) -> None:
        """Recheck after cache I/O, immediately before each new paid invocation."""
        def authorized() -> bool:
            current = self.automatic_sources(title) if self._dispatch_allowed else []
            return any(source in current for source in sources)

        if not authorized():
            raise GenerationSuppressed("Calendar automatic generation is no longer authorized or needs a fresh verified source")
        # An unlink can be visible in memory before its Store write rolls back.
        async with self.cache._write_lock:
            cached = await self.cache.async_find(title, touch=False, prune=False)
        if cached or self.cache.reserved(title):
            raise GenerationSuppressed("An existing image or deletion reservation prevents automatic generation")
        if not authorized():
            raise GenerationSuppressed("Calendar authorization changed while waiting")

    def _snapshot(self) -> CalendarSnapshot:
        # Additive envelope: older versions still see the original per-calendar map.
        return {**self.calendar_titles, "_raw_occurrences": self.raw_occurrences,
                "_calendar_registry_ids": self.calendar_identities, "_coverage_version": 1}

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        if not self._closed:
            for listener in tuple(self._listeners):
                try:
                    listener()
                except Exception:
                    _LOGGER.exception("Activity Images sensor listener failed")

    def display_titles_map(self) -> dict[str, list[str]]:
        """Merged read-only titles; failed calendars retain last-known rows."""
        result: dict[str, list[str]] = {}
        for entity in self.calendars:
            live = self._presentation.get(entity)
            if live is not None:
                result[entity] = list(live.get("titles", []))
            else:
                result[entity] = list(self.calendar_titles.get(entity, []))
        return result

    def display_occurrences_map(self) -> dict[str, list[Occurrence]]:
        """Merged read-only occurrences; failed calendars retain last-known rows."""
        result: dict[str, list[Occurrence]] = {}
        for entity in self.calendars:
            live = self._presentation.get(entity)
            if live is not None:
                result[entity] = [event.copy() for event in live.get("occurrences", [])]
            else:
                result[entity] = [event.copy() for event in self.raw_occurrences.get(entity, [])]
        return result

    def display_stale(self, entity_id: str) -> bool:
        """Per-row display freshness; global complete/stale gate deletion."""
        live = self._presentation.get(entity_id)
        if live is None or live.get("last_error") or not live.get("last_ok"):
            return True
        selected, days = self._current_config()
        if entity_id not in selected or days != self.lookahead_days:
            return True
        # A source that dropped or was replaced after a good scan is stale now,
        # not only after the next scan runs.
        bindings = self._policy_bindings()
        if live["identity"] != bindings.get(entity_id) or not self._still_current(entity_id, live.get("state")):
            return True
        try:
            scanned = datetime.fromisoformat(cast(str, live["last_ok"]))
        except (ValueError, TypeError):
            return True
        return dt_util.now() - scanned > timedelta(minutes=CALENDAR_SCAN_MINUTES + 1)

    @property
    def rules(self) -> list[dict[str, str]]:
        """Pre-escaped native Calendar Card Pro entity entries, including fallback."""
        rules: list[dict[str, str]] = []
        for entity, titles in self.display_titles_map().items():
            patterns: list[str] = []
            for title in titles:
                if url := self.images.get(title):
                    pattern = "^" + escape_event_title(title) + "$"
                    patterns.append(pattern)
                    rules.append({
                        "entity": entity, "allowlist": pattern,
                        "label": url, "label_type": "image",
                    })
            rules.append({
                "entity": entity,
                "blocklist": "|".join(patterns) if patterns else "(?!)",
                "label": _FALLBACK_ICON,
            })
        return rules

    @callback
    def _schedule_scan(self, _event: object = None, *, allow_generation: bool = True) -> None:
        if (self._closed or not self.calendars
                or self.hass.state is not CoreState.running or self._retry_cancel):
            return
        if self._scan_task and not self._scan_task.done():
            self._rescan_needed = True
            self._rescan_allow_generation = self._rescan_allow_generation or allow_generation
            return
        self._scan_task = self.hass.async_create_task(self._drain_scans(allow_generation))

    async def _drain_scans(self, allow_generation: bool = True) -> None:
        while not self._closed:
            self._rescan_needed = False
            self._rescan_allow_generation = False
            await self._async_refresh_once(allow_generation=allow_generation)
            if not self._rescan_needed or self._retry_cancel:
                break
            allow_generation = self._rescan_allow_generation

    @callback
    def _retry_scan(self, _now: datetime, *, allow_generation: bool) -> None:
        self._retry_cancel = None
        self._schedule_scan(allow_generation=allow_generation)

    @callback
    def _scan_failed(self, exc: Exception, *, allow_generation: bool, keep_rescan: bool = False) -> None:
        self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        if not keep_rescan or self._scan_unavailable:
            self._rescan_needed = False
        if not self._scan_unavailable:
            _LOGGER.warning("Unable to refresh Activity Images calendars (%s); retaining cached images", type(exc).__name__)
            self._scan_unavailable = True
        if not self._rescan_needed and self._retry_cancel is None and self._retry_count < len(_RETRY_DELAYS):
            delay = _RETRY_DELAYS[self._retry_count]
            self._retry_count += 1
            self._retry_cancel = async_call_later(self.hass, delay, partial(
                self._retry_scan, allow_generation=allow_generation and not self._generation_suppressed))
        self._notify()

    def _snapshot_titles(self, snapshot: object) -> dict[str, list[str]]:
        """Restore only bounded titles for calendars still explicitly selected."""
        if not isinstance(snapshot, dict):
            return {}
        parsed: dict[str, list[str]] = {}
        seen: set[str] = set()
        for entity in self.calendars:
            values = snapshot.get(entity)
            if not isinstance(values, list):
                continue
            titles: list[str] = []
            for value in values[:512]:
                if not isinstance(value, str):
                    continue
                title = value.strip()
                if (not title or len(title) > 255 or title in titles
                        or (title not in seen and len(seen) >= MAX_TRACKED_TITLES)):
                    continue
                titles.append(title)
                seen.add(title)
            parsed[entity] = titles
        return parsed

    @callback
    def _at_started(self, _hass: HomeAssistant) -> None:
        self._schedule_scan()

    async def async_start(self) -> None:
        """Restore the last snapshot, then defer optional scans until HA is running."""
        if not self.calendars or self._closed or self._start_registered:
            return
        self._start_registered = True
        async with self._lock:
            try:
                snapshot = await self._store.async_load()
                parsed = self._snapshot_titles(snapshot)
                raw = snapshot.get("_raw_occurrences", {}) if isinstance(snapshot, dict) else {}
                self.raw_occurrences = {
                    entity: [event for event in events[:512] if isinstance(event, dict)
                             and isinstance(event.get("raw_summary"), str)
                             and 1 <= len(event["raw_summary"]) <= 1024]
                    for entity, events in raw.items() if entity in self.calendars and isinstance(events, list)
                } if isinstance(raw, dict) else {}
                # Paid identity belongs to ConfigEntry options, never a replaceable display snapshot.
                self.calendar_identities = dict(self._policy_bindings())
                # Restored data is display-only, even when it includes raw titles.
                self._verified_config = None
                bindings = dict(self._policy_bindings())
                self._presentation = {
                    entity: {
                        "titles": list(parsed.get(entity, [])),
                        "occurrences": [event.copy() for event in self.raw_occurrences.get(entity, [])],
                        "last_ok": None,
                        "last_error": "Restored snapshot; awaiting fresh scan",
                        "identity": bindings.get(entity),
                    }
                    for entity in self.calendars
                }
                images = await self.cache.async_find_many(list(dict.fromkeys(
                    title for titles in parsed.values() for title in titles
                )))
                if self._closed:
                    return
                self.calendar_titles = parsed
                self.images = images
                self._notify()
            except Exception:
                _LOGGER.debug("Unable to restore Activity Images calendar snapshot", exc_info=True)
        if self._closed:
            return
        self._unsubscribers.append(
            async_track_time_interval(
                self.hass, self._schedule_scan,
                timedelta(minutes=CALENDAR_SCAN_MINUTES),
            )
        )
        self._state_unsubscribe = async_track_state_change_event(
            self.hass, self.calendars, self._schedule_scan,
        )
        self._unsubscribers.append(async_at_started(self.hass, self._at_started))

    async def async_update_settings(self, settings: Mapping[str, object]) -> None:
        """Apply the latest options between scans, without stopping accepted jobs."""
        async with self._lock:
            if self._closed:
                return
            calendars = tuple(cast(Iterable[str], settings.get(CONF_CALENDARS) or ()))
            days = int(cast(int, settings.get(CONF_LOOKAHEAD_DAYS, DEFAULT_LOOKAHEAD_DAYS)))
            auto_calendars = calendar_auto_ids(settings)
            selection_changed = calendars != self.calendars
            lookahead_changed = days != self.lookahead_days
            demand_changed = selection_changed or lookahead_changed
            enable_generation = bool(set(auto_calendars) - set(self.auto_calendars))
            self.settings = settings
            if not demand_changed and auto_calendars == self.auto_calendars:
                return
            self.calendars, self.lookahead_days = calendars, days
            self.auto_calendars, self.auto_generate = auto_calendars, bool(auto_calendars)
            if self._retry_cancel:
                self._retry_cancel()
                self._retry_cancel = None
            self._retry_count = 0
            if selection_changed:
                self._scan_unavailable = False
            if demand_changed:
                self.last_scan = None
                self.last_error = None
                self._verified_config = None
                self._dispatch_allowed = False
                self._demand_truncated = False
                if lookahead_changed:
                    for data in self._presentation.values():
                        data["last_error"] = "Settings changed; awaiting fresh scan"
            if selection_changed:
                self.calendar_titles = self._snapshot_titles(self.calendar_titles)
                self.raw_occurrences = {entity: events for entity, events in self.raw_occurrences.items() if entity in calendars}
                self.calendar_identities = {entity: identity for entity, identity in self.calendar_identities.items() if entity in calendars}
                self._presentation = {entity: data for entity, data in self._presentation.items() if entity in calendars}
                for entity in calendars:
                    if entity not in self._presentation:
                        self._presentation[entity] = {"titles": [], "occurrences": [], "last_ok": None,
                                                        "last_error": "Awaiting fresh scan", "identity": None}
                wanted = {title for entity in calendars for title in self._presentation[entity]["titles"]}
                if not wanted:
                    wanted = {title for titles in self.calendar_titles.values() for title in titles}
                self.images = {title: url for title, url in self.images.items() if title in wanted}
                if not wanted:
                    self.display_error = None
                if self._state_unsubscribe:
                    self._state_unsubscribe()
                    self._state_unsubscribe = None
                if self._start_registered and calendars:
                    self._state_unsubscribe = async_track_state_change_event(
                        self.hass, calendars, self._schedule_scan,
                    )
                self._snapshot_task = self.hass.async_create_task(
                    async_save_verified(self.hass, self._store, self._snapshot())
                )
                try:
                    await asyncio.shield(self._snapshot_task)
                except Exception as exc:
                    self.last_error = f"Unable to save calendar snapshot: {exc}"
                    _LOGGER.warning("Unable to save updated calendar selection", exc_info=True)
            self._notify()
        if self._closed:
            return
        if not self._start_registered:
            await self.async_start()
        elif demand_changed or enable_generation:
            self._schedule_scan(allow_generation=enable_generation)

    async def async_refresh(self, *, allow_generation: bool = True) -> CalendarStatus:
        """Join the owned scan; public actions must obey the same lifecycle guards."""
        if self._closed or self.hass.state is not CoreState.running:
            return self.status()
        if not self._scan_task or self._scan_task.done():
            self._schedule_scan(allow_generation=allow_generation)
        if self._scan_task and not self._scan_task.done():
            await asyncio.shield(self._scan_task)
        return self.status()

    async def _async_refresh_resolve_only(self) -> CalendarStatus:
        """Keep joined scans nonbillable even when the requesting client disconnects."""
        self._generation_suppressed += 1
        try:
            result, cancelled = await async_drain(self.async_refresh(allow_generation=False))
            if cancelled:
                raise asyncio.CancelledError
            return result
        finally:
            self._generation_suppressed -= 1

    async def async_refresh_for_deletion(self) -> CalendarStatus:
        """Verify live demand without authorizing automatic missing-image jobs."""
        result = await self._async_refresh_resolve_only()
        if self._demand_truncated:
            raise ValueError("Calendar demand exceeded 64 distinct titles or 512 events; permanent deletion is blocked")
        return result

    async def async_refresh_coverage(self) -> CalendarStatus:
        """Use the same scan, but never authorize paid work from the UI."""
        return await self._async_refresh_resolve_only()

    async def _fetch_calendar(self, entity: str, start_iso: str, end_iso: str) -> object:
        async with asyncio.timeout(_CALENDAR_FETCH_TIMEOUT):
            return await self.hass.services.async_call(
                "calendar", "get_events", {
                    "entity_id": [entity],
                    "start_date_time": start_iso,
                    "end_date_time": end_iso,
                },
                blocking=True, return_response=True,
            )

    async def async_read_live_demand(self) -> list[str]:
        """Read fresh deletion demand without changing presentation or taking locks."""
        config = self._current_config()
        calendars, days = config
        bindings = dict(self._policy_bindings())
        states = {entity: self._bound_state(entity, bindings) for entity in calendars}

        def verified() -> bool:
            return (not self._closed and self.hass.state is CoreState.running
                    and config == self._current_config() and bindings == self._policy_bindings()
                    and all(self._still_current(entity, state) for entity, state in states.items()))

        if not verified():
            raise GenerationSuppressed("Calendar demand is unavailable or changed")
        if not calendars:
            return []
        if not self.hass.services.has_service("calendar", "get_events"):
            raise GenerationSuppressed("Calendar service is unavailable")
        now = dt_util.now()
        results = await asyncio.gather(*(self._fetch_calendar(entity, now.isoformat(),
            (now + timedelta(days=days)).isoformat()) for entity in calendars), return_exceptions=True)
        titles: set[str] = set()
        raw_titles: set[str] = set()
        for entity, response in zip(calendars, results, strict=True):
            payload = response.get(entity) if isinstance(response, dict) else None
            events = payload.get("events") if isinstance(payload, dict) else None
            if not isinstance(events, list) or len(events) > 512:
                raise GenerationSuppressed("Calendar demand could not be verified")
            for event in events:
                try:
                    summary = event_summary(event)
                except ValueError as exc:
                    raise GenerationSuppressed(str(exc)) from exc
                if summary is not None:
                    raw, title = summary
                    titles.add(title)
                    raw_titles.add(raw)
                if len(titles) > MAX_TRACKED_TITLES or len(raw_titles) > MAX_TRACKED_TITLES:
                    raise GenerationSuppressed("Calendar demand exceeds the supported limit")
        if not verified():
            raise GenerationSuppressed("Calendar selection changed during verification")
        return sorted(titles)

    async def _async_refresh_once(self, *, allow_generation: bool = True) -> CalendarStatus:
        """Read a 30-day by-default window, group by calendar, resolve, then queue."""
        async with self._lock:
            if (self._closed or not self.calendars
                    or self.hass.state is not CoreState.running):
                return self.status()

            now = dt_util.now()
            end = now + timedelta(days=self.lookahead_days)
            self._scan_in_progress = True
            self._dispatch_allowed = False
            try:
                await self._try_load_ignores_locked()
                bindings = dict(self._policy_bindings())
                start_iso = now.isoformat()
                end_iso = end.isoformat()
                fetch_errors: dict[str, Exception] = {}
                changed_during_fetch: set[str] = set()
                fetch_results: dict[str, object] = {}
                fetched_states: dict[str, BoundState] = {}
                if not self.hass.services.has_service("calendar", "get_events"):
                    for entity in self.calendars:
                        fetch_errors[entity] = ValueError("calendar.get_events is not ready")
                else:
                    for entity in self.calendars:
                        state = self._bound_state(entity, bindings)
                        if state is None:
                            fetch_errors[entity] = ValueError(f"Calendar is not ready or registry identity changed: {entity}")
                            continue
                        fetched_states[entity] = state
                    if fetched_states:
                        task_list = [self.hass.async_create_task(self._fetch_calendar(entity, start_iso, end_iso)) for entity in fetched_states]
                        self._fetch_tasks.update(task_list)
                        try:
                            gathered = await asyncio.gather(*task_list, return_exceptions=True)
                        except asyncio.CancelledError:
                            for task in task_list:
                                task.cancel()
                            with suppress(asyncio.CancelledError):
                                await asyncio.gather(*task_list, return_exceptions=True)
                            raise
                        finally:
                            self._fetch_tasks.difference_update(task_list)
                        for entity, result in zip(fetched_states, gathered, strict=True):
                            if isinstance(result, asyncio.CancelledError):
                                # A cancelled gather raises above; a cancelled result belongs to this source.
                                fetch_errors[entity] = ValueError(f"Calendar read cancelled: {entity}")
                            elif isinstance(result, Exception):
                                fetch_errors[entity] = result
                            elif not self._still_current(entity, fetched_states[entity]):
                                changed_during_fetch.add(entity)
                                fetch_errors[entity] = ValueError(f"Calendar changed during fetch: {entity}")
                            else:
                                fetch_results[entity] = result
                if self._closed:
                    return self.status()
                rows: dict[str, CalendarPresentation] = {}
                truncated = False
                for entity in self.calendars:
                    response = fetch_results.get(entity)
                    if entity not in fetch_errors:
                        try:
                            if not isinstance(response, dict):
                                raise ValueError("calendar.get_events did not return a calendar mapping")
                            if entity not in response:
                                raise ValueError(f"No calendar event data returned for {entity}")
                            payload = response[entity]
                            events = payload.get("events") if isinstance(payload, dict) else None
                            if not isinstance(events, list):
                                raise ValueError(f"Invalid event response for {entity}")
                            records: list[Occurrence] = []
                            for event in events[:512]:
                                if summary := event_summary(event):
                                    records.append({
                                        "raw_summary": summary[0],
                                        "start": event.get("start") if isinstance(event.get("start"), str) else None,
                                        "end": event.get("end") if isinstance(event.get("end"), str) else None,
                                    })
                            truncated |= len(events) > 512
                            rows[entity] = {"titles": [], "occurrences": records, "last_ok": start_iso,
                                            "last_error": None, "identity": bindings[entity],
                                            "state": fetched_states[entity], "verified": len(events) <= 512}
                            continue
                        except ValueError as exc:
                            fetch_errors[entity] = exc
                    previous = self._presentation.get(entity)
                    error = fetch_errors[entity]
                    rows[entity] = {
                        "titles": previous["titles"] if previous else self.calendar_titles.get(entity, []),
                        "occurrences": previous["occurrences"] if previous else self.raw_occurrences.get(entity, []),
                        "last_ok": previous["last_ok"] if previous else None,
                        "last_error": f"{type(error).__name__}: {str(error)[:200]}",
                        "identity": previous["identity"] if previous else None,
                    }
                global_limit = _limit_display(rows)
                parsed = {entity: row["titles"] for entity, row in rows.items()}
                wanted = list(dict.fromkeys(
                    title for titles in parsed.values() for title in titles
                ))
                if fetch_errors or self._generation_suppressed or not allow_generation:
                    images = {}
                    for title in wanted:
                        if url := await self.cache.async_find(title, touch=False, prune=False):
                            images[title] = url
                else:
                    images = await self.cache.async_find_many(wanted)
                if self._closed:
                    return self.status()
                if fetch_errors:
                    self._verified_config = None
                else:
                    occurrences = {entity: row["occurrences"] for entity, row in rows.items()}
                    snapshot: CalendarSnapshot = {**parsed, "_raw_occurrences": occurrences,
                                                  "_calendar_registry_ids": bindings, "_coverage_version": 1}
                    self._snapshot_task = self.hass.async_create_task(async_save_verified(self.hass, self._store, snapshot))
                    await asyncio.shield(self._snapshot_task)
                    if self._closed:
                        return self.status()
                    self._retry_count = 0
                    if self._scan_unavailable:
                        _LOGGER.info("Activity Images calendar refresh recovered")
                        self._scan_unavailable = False
                    self.calendar_titles = parsed
                    self.raw_occurrences = occurrences
                    self.calendar_identities = bindings
                    self._demand_truncated = truncated or global_limit
                    self._verified_config = (self.calendars, self.lookahead_days)
                    self.last_scan = start_iso
                    self.last_error = None
                automatic = calendar_auto_ids(self.settings)
                for entity, row in rows.items():
                    if global_limit or entity not in automatic:
                        row["verified"] = False
                self._presentation = rows
                self.images = images
                self.display_error = None
                self._scan_in_progress = False
                await self._async_enqueue_verified_missing(images, allow_generation=allow_generation)
                if fetch_errors:
                    first_entity, error = next(iter(fetch_errors.items()))
                    if len(fetch_errors) > 1:
                        error = ValueError(f"{len(fetch_errors)} calendars failed; first {first_entity}: {error}")
                    # A state-change listener may already have queued the fresh read.
                    self._scan_failed(error, allow_generation=allow_generation,
                                      keep_rescan=fetch_errors.keys() == changed_during_fetch)
                else:
                    self._notify()
            except asyncio.CancelledError:
                self._dispatch_allowed = False
                raise
            except Exception as exc:
                self._dispatch_allowed = False
                # Keep last successful map during outages, but mark display rows stale.
                if not self._closed:
                    message = f"{type(exc).__name__}: {str(exc)[:200]}"
                    for entity in self.calendars:
                        live = self._presentation.get(entity)
                        if live is None:
                            self._presentation[entity] = {
                                "titles": list(self.calendar_titles.get(entity, [])),
                                "occurrences": [event.copy() for event in self.raw_occurrences.get(entity, [])],
                                "last_ok": None,
                                "last_error": message,
                                "identity": self.calendar_identities.get(entity),
                            }
                        else:
                            live["last_error"] = message
                    self._scan_failed(exc, allow_generation=allow_generation)
            finally:
                self._scan_in_progress = False
            return self.status()

    @callback
    def image_saved(self, _title: str, _url: str) -> None:
        """Triggered after cache persistence; never rescan calendars for new PNGs."""
        if self._closed:
            return
        if self._reconcile_task and not self._reconcile_task.done():
            self._reconcile_needed = True
            return
        self._reconcile_task = self.hass.async_create_task(self._drain_reconciles())

    async def _drain_reconciles(self) -> None:
        while not self._closed:
            self._reconcile_needed = False
            await self.async_reconcile(display_only=True)
            if not self._reconcile_needed:
                break

    async def async_reconcile(self, *, display_only: bool = False) -> None:
        async with self._lock:
            if self._closed:
                return
            wanted = list(dict.fromkeys(
                title for titles in self.display_titles_map().values() for title in titles
            ))
            if display_only:
                images: dict[str, str] = {}
                try:
                    for title in wanted:
                        if url := await self.cache.async_find(title, touch=False, prune=False):
                            images[title] = url
                except (OSError, MappingConflict):
                    if not self._closed and self.display_error is None:
                        self.display_error = "Calendar image refresh failed; showing the last known images. Refresh coverage to retry."
                        self._notify()
                    return
            else:
                # Confirmed cleanup relies on lookup and persistence failures propagating.
                images = await self.cache.async_find_many(wanted) if wanted else {}
            if not self._closed and (images != self.images or self.display_error is not None):
                self.images = images
                self.display_error = None
                self._notify()

    def status(self) -> CalendarStatus:
        stale = self.coverage_stale()
        return {
            "calendars": list(self.calendars),
            "tracked_titles": sum(len(items) for items in self.display_titles_map().values()),
            "images": len(self.images),
            "last_scan": self.last_scan,
            "error": self.last_error or self._ignore_error or self.display_error,
            "ignore_error": self._ignore_error,
            "automatic_generation": bool(calendar_auto_ids(self.settings)),
            "complete": not self._demand_truncated and not stale,
            "stale": stale,
        }

    async def async_shutdown(self) -> None:
        """Stop polling and pending scans; never interrupt the generator itself."""
        self._closed = True
        if self._retry_cancel:
            self._retry_cancel()
            self._retry_cancel = None
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()
        if self._state_unsubscribe:
            self._state_unsubscribe()
            self._state_unsubscribe = None
        for task in (self._scan_task, self._reconcile_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        for fetch_task in list(self._fetch_tasks):
            if not fetch_task.done():
                fetch_task.cancel()
                with suppress(asyncio.CancelledError):
                    await fetch_task
        self._fetch_tasks.clear()
        # Executor writes cannot be cancelled; finish this instance's write before reload.
        if self._snapshot_task:
            try:
                await asyncio.shield(self._snapshot_task)
            except Exception:
                _LOGGER.warning("Unable to save Activity Images calendar snapshot", exc_info=True)
        self._listeners.clear()
