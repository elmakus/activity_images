"""Calendar cost boundaries with real queue/cache code and fake HA providers."""
from __future__ import annotations

import asyncio
import importlib
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
import test_behavior as behavior

behavior._load_integration_entrypoint()
settings_api = importlib.import_module("custom_components.activity_images.settings")
ConfigEntrySettings = importlib.import_module("custom_components.activity_images.settings_schema").ConfigEntrySettings

ha = behavior.ha
configured = behavior.configured
const = behavior.const_module


def calendar(ha, configured, monkeypatch, summaries, *, automatic=True):
    events = {"calendar.school": {"events": [
        {"summary": summary, "start": "2026-11-15", "end": "2026-11-16"}
        for summary in summaries
    ]}}
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=automatic,
    )
    return adapter, queue, events


@pytest.mark.asyncio
async def test_ignore_preserves_raw_case_time_whitespace_and_unicode(ha, configured, monkeypatch):
    titles = ["Basen 9:15", "Basen 9:16", "basen 9:15", "Basen 9:15 ",
              " Basen 9:15", "Basen", "Café", "Cafe\u0301", "[A].*", "[a].*"]
    adapter, queue, _ = calendar(ha, configured, monkeypatch, titles + [titles[0]])
    await adapter.async_setup()
    await adapter.async_ignore(titles[0], True, 0)
    await adapter.async_ignore("Café", True, 1)
    await adapter.async_ignore("[A].*", True, 2)
    await adapter.async_refresh()
    assert {event["raw_summary"] for event in adapter.raw_occurrences["calendar.school"]} == set(titles)
    sources = {source["raw_summary"] for source in adapter.automatic_sources()}
    assert sources == set(titles) - {titles[0], "Café", "[A].*"}
    assert len(queue._pending) == len({behavior.cache_module.normalize_title(t) for t in sources})
    assert not ha.services.calls
    saved = deepcopy(ha.saved[adapter._ignore_store.key])
    assert set(saved["titles"]) == {titles[0], "Café", "[A].*"}
    restored, _, _ = calendar(ha, configured, monkeypatch, [])
    await restored.async_setup()
    assert restored.ignored_titles == adapter.ignored_titles
    assert restored.ignore_revision == 3
    await adapter.async_shutdown()
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_ignore_conflict_storage_failure_and_unignore_are_nonbillable(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Future title"])
    await adapter.async_refresh_coverage()
    assert queue._pending == [] and not ha.services.calls
    await adapter.async_ignore("Future title", True, 0)
    with pytest.raises(ValueError, match="changed elsewhere"):
        await adapter.async_ignore("Different", True, 0)
    original = adapter._ignore_store.async_save

    async def fail(_data):
        raise OSError("Synthetic disk failure")

    monkeypatch.setattr(adapter._ignore_store, "async_save", fail)
    with pytest.raises(OSError):
        await adapter.async_ignore("Different", True, 1)
    assert adapter.ignore_revision == 1 and adapter.ignored_titles == {"Future title"}
    monkeypatch.setattr(adapter._ignore_store, "async_save", original)
    await adapter.async_ignore("Future title", False, 1)
    assert adapter.ignored_titles == set() and queue._pending == [] and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_cancelled_coverage_refresh_drains_joined_automatic_scan(ha, configured, monkeypatch):
    adapter, queue, events = calendar(ha, configured, monkeypatch, ["Do not enqueue"])
    entered, release = asyncio.Event(), asyncio.Event()

    async def get_events(_call):
        entered.set()
        await release.wait()
        return events

    ha.services.async_register("calendar", "get_events", get_events)
    automatic = asyncio.create_task(adapter.async_refresh())
    await entered.wait()
    readonly = asyncio.create_task(adapter.async_refresh_coverage())
    await asyncio.sleep(0)
    readonly.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await readonly
    await automatic
    assert queue._pending == [] and not ha.services.calls
    assert adapter._generation_suppressed == 0
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["ignore", "disable"])
async def test_acknowledged_edit_blocks_queued_job_after_generator_wait(ha, configured, monkeypatch, edit):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Waiting activity"])
    engine = configured[1]
    entry = SimpleNamespace(entry_id="entry", data=dict(engine.settings), options={})
    entry.runtime_data = SimpleNamespace(calendar=adapter)
    ha.config_entries.async_entries = lambda _domain: [entry]
    adapter.settings = engine.settings = ConfigEntrySettings(entry)
    await adapter.async_refresh()
    assert queue._pending == ["Waiting activity"]
    entered = asyncio.Event()
    generate = engine.async_generate

    async def waiting(*args, **kwargs):
        entered.set()
        return await generate(*args, **kwargs)

    monkeypatch.setattr(engine, "async_generate", waiting)
    async with engine._lock:
        work = asyncio.create_task(queue._run())
        await entered.wait()
        if edit == "ignore":
            await adapter.async_ignore("Waiting activity", True, adapter.ignore_revision)
        else:
            await settings_api.save_settings(ha, {const.CONF_AUTO_CALENDARS: []}, settings_api.revision(entry))
    await asyncio.wait_for(work, 3)
    assert not ha.services.calls and not queue._pending
    assert queue._jobs[-1]["state"] == "cancelled"
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_manual_candidate_remains_authorized_for_an_ignored_title(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Manual activity"], automatic=False)
    await adapter.async_refresh_coverage()
    await adapter.async_ignore("Manual activity", True, 0)
    job = await queue.async_candidate("Manual activity")
    await queue._run()
    assert len(ha.services.calls) == 1
    assert queue._job(job["id"])["state"] == "review"
    assert adapter.ignored_titles == {"Manual activity"}
    assert configured[0].exact("Manual activity") is None
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_legacy_pending_background_work_requires_review(ha, configured, monkeypatch):
    queue = behavior.queue_module.ActivityImageQueue(ha, configured[1])
    ha.saved[queue._store.key] = {"pending": ["Legacy activity"], "failed": {}}
    monkeypatch.setattr(queue, "_kick", lambda: None)
    await queue.async_setup()
    assert queue._pending == [] and not ha.services.calls
    assert queue._jobs[0]["state"] == "interrupted"
    assert "legacy activity" in queue._retry_blocked
    await queue.async_shutdown()


@pytest.mark.asyncio
async def test_discovery_and_all_coverage_queries_refresh_and_ignore_make_zero_paid_calls(ha, configured, monkeypatch):
    from test_library import picture

    from custom_components.activity_images.calendar_api import coverage, discover
    from custom_components.activity_images.library import ActivityImageLibrary

    events = {
        "calendar.school": {"events": [{"summary": title} for title in ["Morning", "Morning", "Morning ", "Other"]]},
        "calendar.work": {"events": [{"summary": "Morning"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True, calendars=("calendar.school", "calendar.work"),
    )
    cache = configured[0]
    picture(ha, "available.png")
    await cache.async_remember("Morning", "/local/activity_images/available.png")
    runtime = SimpleNamespace(calendar=adapter, queue=queue, cache=cache, library=ActivityImageLibrary(ha, cache))
    await adapter.async_refresh_coverage()
    await adapter.async_ignore("Dormant ignored ", True, 0)
    await adapter.async_ignore("Morning ", True, 1)
    result = await coverage(runtime)
    assert result["stats"] == {"titles": 4, "available": 2, "missing": 2, "ignored": 2, "queued": 0, "failed": 0}
    morning = next(item for item in result["items"] if item["raw_summary"] == "Morning")
    assert morning["occurrence_count"] == 3 and len(morning["calendars"]) == 2
    assert morning["resolution"] == "normalized" and morning["image"]["id"]
    ignored = next(item for item in result["items"] if item["raw_summary"] == "Morning ")
    assert ignored["ignored"] and ignored["image_status"] == "available" and not ignored["eligible_for_auto"]
    assert (await coverage(runtime, filter="ignored"))["total"] == 2
    assert (await coverage(runtime, query="morning"))["total"] == 2
    assert (await coverage(runtime, calendar="calendar.work"))["total"] == 1
    assert (await coverage(runtime, sort="occurrences", limit=1))["items"][0]["raw_summary"] == "Morning"
    assert (await coverage(runtime, offset=1, limit=1))["total"] == 4
    entities = discover(adapter)["entities"]
    assert all(entity["available"] for entity in entities)
    assert next(entity for entity in entities if entity["entity_id"] == "calendar.test")["monitor"] is False
    assert queue._pending == [] and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{}, {"summary": None}, "not an event"])
async def test_malformed_partial_demand_cannot_authorize_generation(ha, configured, monkeypatch, bad):
    adapter, queue, events = calendar(ha, configured, monkeypatch, ["Valid"])
    events["calendar.school"]["events"].append(bad)
    await adapter.async_refresh()
    assert adapter.status()["complete"] is False
    assert adapter.automatic_sources() == [] and queue._pending == [] and not ha.services.calls
    await adapter.async_shutdown()


class ProviderServerError(Exception):
    status = 500


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [TimeoutError, ConnectionError, ProviderServerError, asyncio.CancelledError])
async def test_unknown_paid_outcome_is_never_replayed_by_scans_refresh_or_restart(ha, configured, monkeypatch, outcome):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Uncertain activity"])
    await adapter.async_refresh()
    attempts = []
    call = ha.services.async_call

    async def uncertain(*args, **kwargs):
        if args[:2] != ("ai_task", "generate_image"):
            return await call(*args, **kwargs)
        attempts.append(1)
        raise outcome("Provider may already have accepted the image")

    monkeypatch.setattr(ha.services, "async_call", uncertain)
    if outcome is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await queue._run()
        assert queue._jobs[-1]["state"] == "interrupted"
    else:
        await queue._run()
        assert queue._jobs[-1]["state"] == "failed"
    assert attempts == [1]
    await adapter.async_refresh_coverage()
    await adapter.async_refresh()
    assert attempts == [1] and queue._pending == []
    await queue.async_shutdown()
    restored = behavior.queue_module.ActivityImageQueue(ha, configured[1])
    monkeypatch.setattr(restored, "_kick", lambda: None)
    await restored.async_setup()
    assert restored._pending == []
    if outcome is asyncio.CancelledError:
        assert "uncertain activity" in restored._retry_blocked
    else:
        assert "uncertain activity" in restored._failed
    assert await restored.async_enqueue(["Uncertain activity"]) == []
    await restored.async_clear_errors(preserve_retry_blocks=True)
    assert await restored.async_enqueue(["Uncertain activity"]) == []
    await restored.async_shutdown()
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_ignore_acknowledgement_during_cache_wait_prevents_new_attempt(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Wait for cache"])
    await adapter.async_refresh()
    cache = configured[0]
    find = cache.async_find
    entered, release = asyncio.Event(), asyncio.Event()

    async def waiting(title, **kwargs):
        result = await find(title, **kwargs)
        if kwargs.get("prune") is False:
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(cache, "async_find", waiting)
    work = asyncio.create_task(queue._run())
    await entered.wait()
    await adapter.async_ignore("Wait for cache", True, adapter.ignore_revision)
    release.set()
    await asyncio.wait_for(work, 3)
    assert not ha.services.calls and queue._jobs[-1]["state"] == "cancelled"
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_sibling", [False, True])
async def test_rate_limit_retry_requires_a_still_authorized_raw_source(ha, configured, monkeypatch, has_sibling):
    from custom_components.activity_images import retry

    events = {"calendar.school": {"events": [{"summary": "Rate limited"}]},
              "calendar.work": {"events": [{"summary": "Rate LIMITED!"}] if has_sibling else []}}
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True, calendars=tuple(events))
    await adapter.async_refresh()
    attempts = []
    call = ha.services.async_call

    class Rejected(Exception):
        status = 429

    async def rejected_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise Rejected("Explicit rejection")
        return await call(*args, **kwargs)

    async def backoff(_seconds):
        await adapter.async_ignore("Rate limited", True, adapter.ignore_revision)

    monkeypatch.setattr(ha.services, "async_call", rejected_once)
    monkeypatch.setattr(retry.asyncio, "sleep", backoff)
    await queue._run()
    assert len(attempts) == (2 if has_sibling else 1)
    assert queue._jobs[-1]["state"] == ("completed" if has_sibling else "cancelled")
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_already_dispatched_provider_result_is_kept_after_ignore(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Already dispatched"])
    await adapter.async_refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    call = ha.services.async_call

    async def provider(*args, **kwargs):
        entered.set()
        await release.wait()
        return await call(*args, **kwargs)

    monkeypatch.setattr(ha.services, "async_call", provider)
    work = asyncio.create_task(queue._run())
    await entered.wait()
    await adapter.async_ignore("Already dispatched", True, adapter.ignore_revision)
    release.set()
    await asyncio.wait_for(work, 3)
    assert len(ha.services.calls) == 1 and queue._jobs[-1]["state"] == "completed"
    assert configured[0].exact("Already dispatched") and "Already dispatched" in adapter.ignored_titles
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_auto", [False, True])
async def test_native_migration_preserves_only_prior_selected_authorization_and_registry_binding(ha, monkeypatch, legacy_auto):
    behavior._load_integration_entrypoint()
    entry = SimpleNamespace(entry_id="migrated", data={const.CONF_AI_ENTITY: "ai_task.mock"},
                            options={const.CONF_CALENDARS: ["calendar.school"], const.CONF_AUTO_GENERATE: legacy_auto,
                                     "unrelated": {"preserved": True}})
    settings_api.migrate_settings(ha, entry)
    assert entry.options[const.CONF_AUTO_CALENDARS] == (["calendar.school"] if legacy_auto else [])
    assert entry.options[const.CONF_AUTO_GENERATE] is False
    assert entry.options[const.CALENDAR_BINDINGS] == {"calendar.school": "registry-calendar.school"}
    assert entry.options["unrelated"] == {"preserved": True}
    before = deepcopy(entry.options)
    ha.registry["calendar.school"].id = "unrelated-replacement"
    settings_api.migrate_settings(ha, entry)
    assert entry.options == before  # Restart cannot bind a reused entity ID again.


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [None, {}, {"_calendar_registry_ids": "corrupt"}])
async def test_lost_or_corrupt_display_snapshot_cannot_rebind_a_reused_calendar(ha, configured, monkeypatch, snapshot):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Replacement title"])
    entry = SimpleNamespace(entry_id="bound", data=dict(configured[1].settings), options={})
    configured[1].settings = ConfigEntrySettings(entry)
    await adapter.async_shutdown()
    ha.saved[adapter._store.key] = snapshot
    ha.registry["calendar.school"].id = "unrelated-replacement"
    restored = type(adapter)(ha, configured[0], queue, configured[1].settings)
    await restored.async_setup()
    await restored.async_start()
    await restored.async_refresh()
    assert restored.last_error and "identity" in restored.last_error
    assert queue._pending == [] and restored.automatic_sources() == [] and not ha.services.calls
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_sidebar_auto_enable_requires_confirmation_and_legacy_writes_are_rejected(ha, monkeypatch):
    behavior._load_integration_entrypoint()
    entry = SimpleNamespace(entry_id="options", data={const.CONF_AI_ENTITY: "ai_task.mock"}, options={})
    ha.config_entries.async_entries = lambda _domain: [entry]
    changes = {const.CONF_CALENDARS: ["calendar.school"], const.CONF_AUTO_CALENDARS: ["calendar.school"]}
    revision = settings_api.revision(entry)
    with pytest.raises(ValueError, match="paid confirmation"):
        await settings_api.save_settings(ha, changes, revision)
    assert entry.options == {}
    await settings_api.save_settings(ha, changes, revision, confirm_auto=True)
    assert entry.options[const.CONF_AUTO_CALENDARS] == ["calendar.school"]
    revision = settings_api.revision(entry)
    with pytest.raises(ValueError, match="legacy flag"):
        await settings_api.save_settings(ha, {const.CONF_AUTO_GENERATE: True}, revision)
    await settings_api.save_settings(ha, {const.CONF_AUTO_CALENDARS: []}, revision)
    assert not ha.services.calls


@pytest.mark.asyncio
async def test_ignored_titles_remain_consumers_for_permanent_deletion(ha, configured, monkeypatch):
    from test_library import picture

    from custom_components.activity_images.library import ActivityImageLibrary
    from custom_components.activity_images.library_deletion import (
        ActivityImageDeletions,
    )

    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Keep this image"])
    picture(ha, "consumer.png")
    await configured[0].async_remember("Keep this image", "/local/activity_images/consumer.png")
    await adapter.async_refresh_coverage()
    await adapter.async_ignore("Keep this image", True, 0)
    deletions = ActivityImageDeletions(ha, ActivityImageLibrary(ha, configured[0]), queue, adapter)
    plan = await deletions.async_plan([deletions.library.image_id("consumer.png")])
    assert plan["items"][0]["needed_titles"] == ["Keep this image"]
    assert plan["items"][0]["safe_without_regeneration"] is False
    assert not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_public_clear_errors_never_rearms_unknown_calendar_outcomes(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Unknown result"])
    integration = behavior._load_integration_entrypoint()
    await integration.async_setup(ha, {})
    ha.config_entries.async_entries = lambda *_: [SimpleNamespace(runtime_data=SimpleNamespace(queue=queue, ready=True))]
    attempts = []
    call = ha.services.async_call

    async def uncertain(*args, **kwargs):
        if args[:2] != ("ai_task", "generate_image"):
            return await call(*args, **kwargs)
        attempts.append(1)
        raise TimeoutError("Unknown provider outcome")

    monkeypatch.setattr(ha.services, "async_call", uncertain)
    await adapter.async_refresh()
    await queue._run()
    result = await ha.services.async_call("activity_images", "clear_errors", {})
    assert result == {"cleared": 1}
    await adapter.async_refresh()
    assert attempts == [1] and queue._pending == [] and "unknown result" in queue._retry_blocked
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_corrupt_ignore_storage_keeps_library_and_manual_candidates_available(ha, monkeypatch):
    integration = behavior._load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = behavior.MockConfigEntry()
    entry.options = {const.CONF_CALENDARS: ["calendar.school"], const.CONF_AUTO_GENERATE: True}
    ha.saved["activity_images_ignored_titles"] = {"titles": "not a list", "revision": 1}
    monkeypatch.setattr(integration.ActivityImageQueue, "_kick", lambda _self: None)

    async def events(_call):
        return {"calendar.school": {"events": [{"summary": "Manual despite ignore storage failure"}]}}

    ha.services.async_register("calendar", "get_events", events)
    assert await integration.async_setup_entry(ha, entry)
    runtime: Any = entry.runtime_data
    await runtime.calendar.async_refresh()
    assert "automatic generation is blocked" in runtime.calendar.status()["ignore_error"]
    assert runtime.calendar.automatic_sources() == [] and runtime.queue._pending == []
    assert (await runtime.library.async_list())["total"] == 0 and not ha.services.calls
    job = await runtime.queue.async_candidate("Manual despite ignore storage failure")
    await runtime.queue._run()
    assert runtime.queue._job(job["id"])["state"] == "review" and len(ha.services.calls) == 1
    assert await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_legacy_trimmed_snapshot_never_invents_an_original_raw_summary(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Basen 9:15 "])
    ha.saved[adapter._store.key] = {"calendar.school": ["Basen 9:15"]}
    ha.state = "not_running"
    await adapter.async_setup()
    await adapter.async_start()
    assert adapter.calendar_titles == {"calendar.school": ["Basen 9:15"]}
    assert adapter.raw_occurrences == {} and adapter.automatic_sources() == []
    assert adapter.status()["stale"] and queue._pending == []
    ha.state = "running"
    await adapter.async_refresh_coverage()
    assert adapter.raw_occurrences["calendar.school"][0]["raw_summary"] == "Basen 9:15 "
    assert queue._pending == [] and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["expired", "unavailable", "identity", "truncated"])
async def test_pending_calendar_job_needs_current_verified_source(ha, configured, monkeypatch, change):
    from datetime import UTC, datetime, timedelta

    adapter, queue, events = calendar(ha, configured, monkeypatch, ["Verified demand"])
    await adapter.async_refresh()
    assert queue._pending == ["Verified demand"]
    if change == "expired":
        adapter._presentation["calendar.school"]["last_ok"] = (datetime.now(UTC) - timedelta(minutes=17)).isoformat()
    elif change == "unavailable":
        ha._states["calendar.school"].state = "unavailable"
    elif change == "identity":
        ha.registry["calendar.school"].id = "unrelated-replacement"
    else:
        events["calendar.school"]["events"] = [{"summary": "Verified demand"}] * 513
        await adapter.async_refresh()
        assert adapter._demand_truncated
    await queue._run()
    assert not ha.services.calls and queue._jobs[-1]["state"] == "cancelled"
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_both", [False, True])
async def test_raw_ignored_sibling_cannot_authorize_but_unignored_normalized_sibling_can(ha, configured, monkeypatch, ignore_both):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Shared title", "Shared title "])
    await adapter.async_setup()
    await adapter.async_ignore("Shared title", True, 0)
    if ignore_both:
        await adapter.async_ignore("Shared title ", True, 1)
    await adapter.async_refresh()
    await queue._run()
    assert len(ha.services.calls) == (0 if ignore_both else 1)
    assert "Shared title" in adapter.ignored_titles
    assert ("Shared title " in adapter.ignored_titles) is ignore_both
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_mixed_failure_keeps_display_and_only_healthy_authorization(ha, configured, monkeypatch):
    from test_library import picture

    from custom_components.activity_images.calendar_api import coverage
    from custom_components.activity_images.library import ActivityImageLibrary

    events = {
        "calendar.school": {"events": [{"summary": "School Party"}, {"summary": "Shared Title"}]},
        "calendar.work": {"events": [{"summary": "Work Meeting"}, {"summary": "Shared Title "}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    picture(ha, "shared.png")
    await configured[0].async_remember("Shared Title", "/local/activity_images/shared.png")
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    assert queue._pending
    pending_before = list(queue._pending)
    canonical_titles = deepcopy(adapter.calendar_titles)
    canonical_raw = deepcopy(adapter.raw_occurrences)

    async def mixed(call):
        requested = call.data.get("entity_id", [])
        if isinstance(requested, str):
            requested = [requested]
        if "calendar.work" in requested:
            raise RuntimeError("work provider down")
        return {"calendar.school": {"events": [{"summary": "Shared Title"}]}}  # Healthy removal.

    ha.services.async_register("calendar", "get_events", mixed)
    result = await adapter.async_refresh()
    assert result["complete"] is False and result["stale"] is True
    assert "work provider down" in (result["error"] or "")
    assert adapter.calendar_titles == canonical_titles  # Authority unchanged.
    assert adapter.raw_occurrences == canonical_raw
    assert [(s["calendar_entity_id"], s["raw_summary"]) for s in adapter.automatic_sources()] == [("calendar.school", "Shared Title")]
    assert queue._pending == pending_before and not ha.services.calls  # Cached healthy title needs no new job.
    display = adapter.display_titles_map()
    assert display["calendar.school"] == ["Shared Title"]  # Healthy removal disappears.
    assert display["calendar.work"] == canonical_titles["calendar.work"]  # Failed retains.
    assert adapter.display_stale("calendar.school") is False
    assert adapter.display_stale("calendar.work") is True
    rules = {rule["entity"]: rule for rule in adapter.rules if rule.get("label_type") == "image"}
    assert "calendar.school" in rules and "calendar.work" in rules  # Healthy fresh + failed retained.
    runtime = SimpleNamespace(calendar=adapter, queue=queue, cache=configured[0],
                              library=ActivityImageLibrary(ha, configured[0]))
    body = await coverage(runtime)
    assert body["scan"]["complete"] is False
    assert "School Party" not in {item["raw_summary"] for item in body["items"]}
    assert {"Shared Title", "Shared Title "} <= {item["raw_summary"] for item in body["items"]}
    for item in body["items"]:
        assert item["eligible_for_auto"] is False  # Freshness distinct from eligibility.
        for source in item["calendars"]:
            if source["entity_id"] == "calendar.school":
                assert source["stale"] is False
            if source["entity_id"] == "calendar.work":
                assert source["stale"] is True
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_valid_empty_clears_healthy_while_malformed_retains_stale(ha, configured, monkeypatch):
    events = {
        "calendar.school": {"events": [{"summary": "Old school"}]},
        "calendar.work": {"events": [{"summary": "Old work"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    pending_before = list(queue._pending)

    async def empty_vs_malformed(call):
        requested = call.data.get("entity_id", [])
        if isinstance(requested, str):
            requested = [requested]
        if "calendar.school" in requested:
            return {"calendar.school": {"events": []}}  # Valid empty clears.
        return {"calendar.work": {"events": "not a list"}}  # Malformed retains.

    ha.services.async_register("calendar", "get_events", empty_vs_malformed)
    result = await adapter.async_refresh()
    assert result["complete"] is False
    assert adapter.display_titles_map()["calendar.school"] == []
    assert adapter.display_titles_map()["calendar.work"] == ["Old work"]
    assert adapter.display_stale("calendar.school") is False
    assert adapter.display_stale("calendar.work") is True
    assert adapter.automatic_calendar_verified("calendar.school")
    assert not adapter.automatic_calendar_verified("calendar.work")
    assert adapter.automatic_sources() == [] and queue._pending == pending_before
    assert not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_per_calendar_timeout_updates_healthy_and_drains_fetch_tasks(ha, configured, monkeypatch):
    import custom_components.activity_images.calendar_adapter as adapter_module

    events = {
        "calendar.school": {"events": [{"summary": "Fresh school"}]},
        "calendar.work": {"events": [{"summary": "Old work"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    await adapter.async_refresh()
    monkeypatch.setattr(adapter_module, "_CALENDAR_FETCH_TIMEOUT", 0.05)

    async def slow_work(call):
        requested = call.data.get("entity_id", [])
        if isinstance(requested, str):
            requested = [requested]
        if "calendar.work" in requested:
            await asyncio.sleep(0.2)
            return {"calendar.work": {"events": [{"summary": "New work"}]}}
        return {"calendar.school": {"events": [{"summary": "Fresh school"}]}}

    ha.services.async_register("calendar", "get_events", slow_work)
    result = await adapter.async_refresh()
    assert result["complete"] is False
    assert adapter.display_titles_map()["calendar.school"] == ["Fresh school"]
    assert adapter.display_titles_map()["calendar.work"] == ["Old work"]
    assert adapter.display_stale("calendar.work") is True
    assert adapter._fetch_tasks == set()
    assert [(s["calendar_entity_id"], s["raw_summary"]) for s in adapter.automatic_sources()] == [("calendar.school", "Fresh school")]
    assert not ha.services.calls
    await adapter.async_shutdown()
    assert adapter._fetch_tasks == set()


@pytest.mark.asyncio
async def test_unload_during_slow_fetch_commits_nothing_and_cancels_owned_tasks(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "Old"}]}}
    adapter, queue, _ = behavior._calendar_test_setup(ha, configured, monkeypatch, events, enabled=True)
    await adapter.async_refresh()
    assert adapter.calendar_titles == {"calendar.school": ["Old"]}
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(call):
        entered.set()
        await release.wait()
        return {"calendar.school": {"events": [{"summary": "New"}]}}

    ha.services.async_register("calendar", "get_events", slow)
    refreshing = asyncio.create_task(adapter.async_refresh())
    await entered.wait()
    await adapter.async_shutdown()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await refreshing
    assert adapter.calendar_titles == {"calendar.school": ["Old"]}
    assert adapter.display_titles_map()["calendar.school"] == ["Old"]
    assert queue._pending == ["Old"] and not ha.services.calls
    assert adapter._fetch_tasks == set()


@pytest.mark.asyncio
async def test_settings_lookahead_marks_display_stale_without_partial_authorization(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Stay"], automatic=True)
    await adapter.async_start()
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    assert adapter.display_stale("calendar.school") is False
    new_settings = dict(adapter.settings)
    new_settings[const.CONF_LOOKAHEAD_DAYS] = 21
    await adapter.async_update_settings(new_settings)
    assert adapter.status()["complete"] is False and adapter.status()["stale"] is True
    assert adapter.display_stale("calendar.school") is True
    assert adapter.automatic_sources() == []
    assert adapter.display_titles_map()["calendar.school"] == ["Stay"]
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    assert adapter.display_stale("calendar.school") is False
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_restored_snapshot_is_display_only_with_stale_live_state(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Persisted"], automatic=True)
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    saved_key = adapter._store.key
    assert ha.saved[saved_key]["calendar.school"] == ["Persisted"]
    await adapter.async_shutdown()
    restored, restored_queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, {"calendar.school": {"events": [{"summary": "Persisted"}]}},
        enabled=True,
    )
    ha.state = "not_running"
    await restored.async_setup()
    await restored.async_start()
    assert restored.calendar_titles == {"calendar.school": ["Persisted"]}
    assert restored.display_titles_map() == {"calendar.school": ["Persisted"]}
    assert restored.display_stale("calendar.school") is True
    assert restored.status()["stale"] is True and restored.status()["complete"] is False
    assert restored.automatic_sources() == [] and restored_queue._pending == []
    ha.state = "running"
    await restored.async_refresh()
    assert restored.status()["complete"] is True
    assert restored.display_stale("calendar.school") is False
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_coverage_disconnect_suppresses_partial_automatic_scan(ha, configured, monkeypatch):
    import custom_components.activity_images.calendar_adapter as adapter_module

    events = {
        "calendar.school": {"events": [{"summary": "Do not enqueue"}]},
        "calendar.work": {"events": [{"summary": "Other"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    entered, release = asyncio.Event(), asyncio.Event()
    retries = []
    monkeypatch.setattr(adapter_module, "async_call_later",
                        lambda _hass, _delay, action: retries.append(action) or (lambda: None))

    async def slow(call):
        entered.set()
        await release.wait()
        requested = call.data.get("entity_id", [])
        if isinstance(requested, str):
            requested = [requested]
        if "calendar.work" in requested:
            raise RuntimeError("Unavailable calendar")
        return {entity: events[entity] for entity in requested if entity in events}

    ha.services.async_register("calendar", "get_events", slow)
    automatic = asyncio.create_task(adapter.async_refresh())
    await entered.wait()
    readonly = asyncio.create_task(adapter.async_refresh_coverage())
    await asyncio.sleep(0)
    readonly.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await readonly
    assert not (await automatic)["complete"]
    assert queue._pending == [] and not ha.services.calls
    assert adapter._generation_suppressed == 0
    retry_scan, = retries
    retry_scan(None)
    await adapter._scan_task
    assert queue._pending == [] and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unavailable", "identity"])
async def test_display_stale_turns_truthful_before_next_scan(ha, configured, monkeypatch, change):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Stay Fresh"], automatic=True)
    await adapter.async_start()
    await adapter.async_refresh()
    assert adapter.status()["complete"] is True
    assert adapter.display_stale("calendar.school") is False
    if change == "unavailable":
        ha._states["calendar.school"].state = "unavailable"
    else:
        ha.registry["calendar.school"].id = "unrelated-replacement"
    assert adapter.display_stale("calendar.school") is True
    assert adapter.display_titles_map()["calendar.school"] == ["Stay Fresh"]
    assert adapter.automatic_sources() == [] and queue._pending == ["Stay Fresh"]
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["data", "options", "both"])
async def test_removed_background_endpoint_is_purged_without_rebinding_calendar(ha, location):
    """Existing migrated settings and their authorization must remain unchanged."""
    entry = SimpleNamespace(
        entry_id="migrated",
        data={const.CONF_AI_ENTITY: "ai_task.mock", "lucida_url": "http://old.invalid", "unrelated_data": 7},
        options={const.CONF_CALENDARS: ["calendar.school"], const.CONF_AUTO_CALENDARS: ["calendar.school"],
                 const.CALENDAR_BINDINGS: {"calendar.school": "old-calendar-binding"},
                 "lucida_url": "http://other.invalid", "unrelated": {"preserved": True}},
    )
    if location == "options":
        entry.data.pop("lucida_url")
    if location == "data":
        entry.options.pop("lucida_url")
    expected_data = {k: v for k, v in entry.data.items() if k != "lucida_url"}
    expected_options = {k: v for k, v in entry.options.items() if k != "lucida_url"}
    settings_api.migrate_settings(ha, entry)
    assert entry.data == expected_data and entry.options == expected_options
    # A reload must not write anything when migration is already complete.
    ha.config_entries.async_update_entry = lambda *args, **kwargs: pytest.fail("Unexpected settings write")
    settings_api.migrate_settings(ha, entry)
    assert not ha.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "timeout", "malformed", "child_cancelled"])
async def test_issue_13_healthy_calendar_can_generate_despite_other_failure(
    ha, configured, monkeypatch, failure,
):
    import custom_components.activity_images.calendar_adapter as adapter_module

    events = {
        "calendar.school": {"events": []},
        "calendar.work": {"events": [{"summary": "Work only"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    monkeypatch.setattr(adapter_module, "_CALENDAR_FETCH_TIMEOUT", 0.02)
    if failure == "unavailable":
        ha._states["calendar.work"].state = "unavailable"
    if failure == "child_cancelled":
        assert (await adapter.async_refresh_coverage())["complete"]
    events["calendar.school"]["events"].append({"summary": "Fresh school"})

    async def mixed(call):
        entity = call.data["entity_id"][0]
        if entity == "calendar.work":
            if failure == "timeout":
                await asyncio.Event().wait()
            elif failure == "malformed":
                return {entity: {"events": "not a list"}}
            elif failure == "child_cancelled":
                dependency = asyncio.get_running_loop().create_future()
                dependency.cancel()
                await dependency
        return {entity: events[entity]}

    ha.services.async_register("calendar", "get_events", mixed)
    try:
        status = await adapter.async_refresh()
        assert not status["complete"] and status["stale"]
        assert adapter.display_titles_map()["calendar.school"] == ["Fresh school"]
        assert adapter.display_titles_map()["calendar.work"] == (["Work only"] if failure == "child_cancelled" else [])
        assert adapter.display_stale("calendar.work")
        assert not adapter.automatic_calendar_verified("calendar.work")
        assert {s["calendar_entity_id"] for s in adapter.automatic_sources()} == {"calendar.school"}
        assert queue._pending == ["Fresh school"]
        await queue._run()
        assert len(ha.services.calls) == 1
        assert queue._jobs[-1]["state"] == "completed"
        assert configured[0].exact("Fresh school")
        assert not configured[0].exact("Work only")
        # Independent automatic permission must never imply deletion permission.
        with pytest.raises(adapter_module.GenerationSuppressed):
            await adapter.async_read_live_demand()
    finally:
        await adapter.async_shutdown()
        await queue.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unavailable", "deselected"])
async def test_issue_13_shared_title_one_healthy_source_one_generation(ha, configured, monkeypatch, change):
    events = {
        "calendar.school": {"events": [{"summary": "Shared title"}]},
        "calendar.work": {"events": [{"summary": "Shared title "}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    try:
        await adapter.async_refresh()
        assert len(queue._pending) == 1
        if change == "unavailable":
            ha._states["calendar.work"].state = "unavailable"
        else:
            # As published by HA before the options listener takes its lock.
            adapter.settings[const.CONF_CALENDARS] = ["calendar.school"]
            adapter.settings[const.CONF_AUTO_CALENDARS] = ["calendar.school"]
        assert {source["calendar_entity_id"] for source in adapter.automatic_sources()} == {"calendar.school"}
        await queue._run()
        assert len(ha.services.calls) == 1
        assert queue._jobs[-1]["state"] == "completed"
    finally:
        await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_issue_13_recovered_calendar_requires_new_scan(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Fresh proof"])
    try:
        await adapter.async_refresh()
        old_state = ha._states["calendar.school"]
        ha._states["calendar.school"] = SimpleNamespace(state="unavailable", attributes=old_state.attributes)
        assert not adapter.automatic_sources()
        ha._states["calendar.school"] = SimpleNamespace(state="on", attributes=old_state.attributes)
        assert not adapter.automatic_sources()
        await queue._run()
        assert not ha.services.calls
        await adapter.async_refresh()
        assert adapter.automatic_calendar_verified("calendar.school")
    finally:
        await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_issue_13_partial_coverage_is_readonly_and_reports_independent_eligibility(ha, configured, monkeypatch):
    from custom_components.activity_images.calendar_api import coverage
    from custom_components.activity_images.library import ActivityImageLibrary

    events = {
        "calendar.school": {"events": [{"summary": "New school"}]},
        "calendar.work": {"events": [{"summary": "Old work"}]},
    }
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True,
        calendars=("calendar.school", "calendar.work"),
    )
    try:
        await adapter.async_refresh_coverage()
        ha._states["calendar.work"].state = "unavailable"
        await adapter.async_refresh_coverage()
        cache = configured[0]
        body = await coverage(SimpleNamespace(calendar=adapter, queue=queue, cache=cache,
                                              library=ActivityImageLibrary(ha, cache)))
        items = {item["raw_summary"]: item for item in body["items"]}
        assert not body["scan"]["complete"]
        assert items["New school"]["image_status"] == "missing"
        assert items["New school"]["eligible_for_auto"]
        assert items["Old work"]["image_status"] == "unknown"
        assert not items["Old work"]["eligible_for_auto"]
        assert not queue._pending and not ha.services.calls
    finally:
        await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_registry_disable_during_coverage_lookup_blocks_every_surface(ha, configured, monkeypatch):
    from custom_components.activity_images.calendar_api import coverage
    from custom_components.activity_images.engine import GenerationSuppressed
    from custom_components.activity_images.library import ActivityImageLibrary

    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Still in HA states"])
    cache = configured[0]
    await adapter.async_refresh_coverage()
    find = cache.async_find

    async def disable_during_lookup(*args, **kwargs):
        result = await find(*args, **kwargs)
        ha.registry["calendar.school"].disabled_by = "user"
        return result

    monkeypatch.setattr(cache, "async_find", disable_during_lookup)
    body = await coverage(SimpleNamespace(calendar=adapter, queue=queue, cache=cache,
                                          library=ActivityImageLibrary(ha, cache)))
    entity = next(e for e in body["entities"] if e["monitor"])
    row, = body["items"]
    assert not entity["available"] and entity["display_stale"] and not entity["automatic_verified"]
    assert row["calendars"][0]["stale"] and not row["calendars"][0]["automatic_verified"]
    assert row["image_status"] == "unknown" and not row["eligible_for_auto"]
    assert not body["scan"]["complete"]
    with pytest.raises(GenerationSuppressed):
        await adapter.async_read_live_demand()
    await adapter.async_refresh()
    assert not queue._pending and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_newly_verified_sibling_supersedes_pending_provenance_once(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "Shared swim"}]}, "calendar.work": {"events": []}}
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True, calendars=tuple(events))
    await adapter.async_refresh()
    original, = queue._jobs
    await adapter.async_ignore("Shared swim", True, 0)
    events["calendar.work"]["events"].append({"summary": "Shared SWIM! "})
    await adapter.async_refresh()
    await adapter.async_refresh()
    assert len(queue._pending) == 1
    assert original["state"] == "cancelled"
    pending = ha.saved[queue._store.key]["jobs"][-1]
    assert pending["sources"] == [{"calendar_entity_id": "calendar.work",
                                   "calendar_registry_id": ha.registry["calendar.work"].id,
                                   "raw_summary": "Shared SWIM! "}]
    await queue._run()
    assert [job["state"] for job in queue._jobs] == ["cancelled", "completed"]
    assert len(ha.services.calls) == 1
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_coverage_cannot_revive_pending_payment_after_state_change(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Old job"])
    await adapter.async_refresh()
    ha._states["calendar.school"] = SimpleNamespace(entity_id="calendar.school", state="on", attributes={})
    await adapter.async_refresh_coverage()
    await queue._run()
    assert not ha.services.calls and queue._jobs[-1]["state"] == "cancelled"
    await adapter.async_refresh()
    await queue._run()
    assert len(ha.services.calls) == 1
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_coverage_joins_automatic_scan_waiting_for_queue_admission(ha, configured, monkeypatch):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Late join"])
    entered = asyncio.Event()
    enqueue = queue.async_enqueue

    async def entering(*args, **kwargs):
        entered.set()
        return await enqueue(*args, **kwargs)

    monkeypatch.setattr(queue, "async_enqueue", entering)
    async with queue._lock:
        auto = asyncio.create_task(adapter.async_refresh())
        await asyncio.wait_for(entered.wait(), 2)
        readonly = asyncio.create_task(adapter.async_refresh_coverage())
        await asyncio.sleep(0)
        readonly.cancel()
    await auto
    with pytest.raises(asyncio.CancelledError):
        await readonly
    assert not queue._pending and not queue._jobs and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["stale", "malformed", "too_many_events", "valid"])
async def test_only_validated_live_titles_compete_for_global_authorization_cap(ha, configured, monkeypatch, other):
    full = [{"summary": f"Work {i}"} for i in range(64)]
    events = {"calendar.work": {"events": full.copy()}, "calendar.school": {"events": []}}
    adapter, queue, _ = behavior._calendar_test_setup(
        ha, configured, monkeypatch, events, enabled=True, calendars=tuple(events))
    await adapter.async_refresh_coverage()
    snapshot = deepcopy(ha.saved[adapter._store.key])
    if other == "stale":
        ha._states["calendar.work"].state = "unavailable"
    elif other == "malformed":
        events["calendar.work"]["events"].append({"summary": None})
    elif other == "too_many_events":
        events["calendar.work"]["events"].extend([full[0]] * 449)
    events["calendar.school"]["events"] = [{"summary": "School activity"}]
    assert not (await adapter.async_refresh())["complete"]
    display = adapter.display_occurrences_map()
    assert len({event["raw_summary"] for rows in display.values() for event in rows}) == 64
    assert queue._pending == ([] if other == "valid" else ["School activity"])
    if other in {"stale", "malformed"}:
        assert ha.saved[adapter._store.key] == snapshot
    await queue._run()
    assert len(ha.services.calls) == (0 if other == "valid" else 1)
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_registry_disable_enable_during_fetch_requires_fresh_source(ha, configured, monkeypatch):
    adapter, queue, events = calendar(ha, configured, monkeypatch, ["Old receipt"])
    entity = "calendar.school"
    async def changed(_call):
        # HA replaces the immutable registry entry on each update, even if
        # the State was never removed and the stable registry ID is unchanged.
        previous = ha.registry[entity]
        ha.registry[entity] = SimpleNamespace(**{**vars(previous), "disabled_by": "user"})
        ha.registry[entity] = SimpleNamespace(**vars(previous))
        return events

    ha.services.async_register("calendar", "get_events", changed)
    status = await adapter.async_refresh()
    assert not status["complete"] and not adapter.automatic_sources() and not queue._pending
    from custom_components.activity_images.engine import GenerationSuppressed
    with pytest.raises(GenerationSuppressed):
        await adapter.async_read_live_demand()
    assert not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{const.CONF_AUTO_CALENDARS: []},
                                     {const.CONF_AUTO_CALENDARS: [], const.CONF_CALENDARS: []}])
async def test_reselecting_before_options_listener_runs_needs_a_fresh_scan(ha, configured, monkeypatch, changes):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Before reselection"])
    engine = configured[1]
    entry = SimpleNamespace(entry_id="entry", data=dict(engine.settings), options={},
                            runtime_data=SimpleNamespace(calendar=adapter))
    ha.config_entries.async_entries = lambda _domain: [entry]
    adapter.settings = engine.settings = ConfigEntrySettings(entry)
    await adapter.async_refresh()
    await settings_api.save_settings(ha, changes, settings_api.revision(entry))
    selected = {const.CONF_CALENDARS: ["calendar.school"], const.CONF_AUTO_CALENDARS: ["calendar.school"]}
    await settings_api.save_settings(ha, selected, settings_api.revision(entry), confirm_auto=True)
    await queue._run()
    assert queue._jobs[-1]["state"] == "cancelled" and not ha.services.calls
    await adapter.async_refresh()
    await queue._run()
    assert len(ha.services.calls) == 1
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["unchanged", "legacy", "rebound"])
async def test_restored_calendar_attempt_cannot_borrow_a_new_identity(ha, configured, monkeypatch, receipt):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["Same event"])
    await adapter.async_refresh()
    await adapter.async_shutdown()
    await queue.async_shutdown()
    if receipt == "legacy":
        del ha.saved[queue._store.key]["jobs"][0]["sources"][0]["calendar_registry_id"]
    elif receipt == "rebound":
        ha.registry["calendar.school"].id = "new-registry-entry"
    restored, worker, _ = calendar(ha, configured, monkeypatch, ["Same event"])
    await worker.async_setup(start_worker=False)
    entered = asyncio.Event()
    engine = configured[1]
    generate = engine.async_generate

    async def waiting(*args, **kwargs):
        entered.set()
        return await generate(*args, **kwargs)

    monkeypatch.setattr(engine, "async_generate", waiting)
    async with engine._lock:
        attempt = asyncio.create_task(worker._run())
        await asyncio.wait_for(entered.wait(), 2)
        await restored.async_refresh()  # A running job's stored receipt is immutable.
        assert restored.automatic_calendar_verified("calendar.school")
    await attempt
    assert len(ha.services.calls) == (1 if receipt == "unchanged" else 0)
    assert worker._jobs[0]["state"] == ("completed" if receipt == "unchanged" else "cancelled")
    await restored.async_refresh()
    await worker._run()
    assert len(ha.services.calls) == 1
    assert worker._jobs[-1]["sources"][0]["calendar_registry_id"] == ha.registry["calendar.school"].id
    await restored.async_shutdown()
    await worker.async_shutdown()


@pytest.mark.asyncio
async def test_failed_store_write_does_not_publish_new_paid_provenance(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "Same swim"}]}, "calendar.work": {"events": []}}
    adapter, queue, _ = behavior._calendar_test_setup(ha, configured, monkeypatch, events, enabled=True,
                                                     calendars=tuple(events))
    await adapter.async_refresh()
    saved = deepcopy(ha.saved[queue._store.key])
    ha._states["calendar.school"].state = "unavailable"
    events["calendar.work"]["events"] = [{"summary": "Same SWIM!"}]

    async def fail(_data):
        raise OSError("Synthetic receipt write failure")

    with monkeypatch.context() as patch:
        patch.setattr(queue._store, "async_save", fail)
        assert "receipt write failure" in (await adapter.async_refresh())["error"]
    assert queue._jobs == saved["jobs"] and queue._pending == saved["pending"]
    assert ha.saved[queue._store.key] == saved
    await queue._run()
    assert queue._jobs[-1]["state"] == "cancelled" and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_dispatch_does_not_bill_for_an_uncommitted_unlink(ha, configured, monkeypatch):
    from test_library import picture

    title, url = "Already linked", "/local/activity_images/kept.png"
    adapter, queue, _ = calendar(ha, configured, monkeypatch, [title])
    await adapter.async_refresh()
    cache = configured[0]
    original = picture(ha, "kept.png")
    before = original.read_bytes()
    await cache.async_link(title, url)
    writing, checking, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    save = cache._store.async_save

    async def fail_unlink(data):
        if not writing.is_set():
            writing.set()
            await release.wait()
            raise OSError("Could not persist unlink")
        await save(data)

    async def authorize(*args):
        checking.set()
        await adapter.async_authorize_generation(*args)

    monkeypatch.setattr(cache._store, "async_save", fail_unlink)
    monkeypatch.setattr(queue, "calendar_authorizer", authorize)
    unlink = asyncio.create_task(cache.async_unlink(title, url))
    await asyncio.wait_for(writing.wait(), 2)
    worker = asyncio.create_task(queue._run())
    await asyncio.wait_for(checking.wait(), 2)
    release.set()
    with pytest.raises(OSError, match="persist unlink"):
        await unlink
    await worker
    assert not ha.services.calls and queue._jobs[-1]["state"] == "cancelled"
    assert cache.exact(title) == url and original.read_bytes() == before
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_coverage_does_not_offer_a_title_linked_during_queue_wait(ha, configured, monkeypatch):
    from test_library import picture

    from custom_components.activity_images.calendar_api import coverage
    from custom_components.activity_images.image_cache import MappingConflict
    from custom_components.activity_images.library import ActivityImageLibrary

    adapter, queue, _ = calendar(ha, configured, monkeypatch, ["New link"])
    await adapter.async_refresh_coverage()
    cache = configured[0]
    picture(ha, "link.png")
    runtime = SimpleNamespace(calendar=adapter, queue=queue, cache=cache, library=ActivityImageLibrary(ha, cache))
    snapshot = queue.async_coverage_snapshot

    async def linked():
        await cache.async_link("New link", "/local/activity_images/link.png")
        return await snapshot()

    with monkeypatch.context() as patch:
        patch.setattr(queue, "async_coverage_snapshot", linked)
        with pytest.raises(MappingConflict):
            await coverage(runtime)
    item, = (await coverage(runtime))["items"]
    assert item["image_status"] == "available" and not item["eligible_for_auto"]
    assert not queue._pending and not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [1, 2])
async def test_state_change_during_fetch_uses_one_coalesced_followup(ha, configured, monkeypatch, changes):
    adapter, queue, _ = calendar(ha, configured, monkeypatch, [])
    calls = 0

    async def changing(_call):
        nonlocal calls
        calls += 1
        if calls <= changes:
            ha._states["calendar.school"] = SimpleNamespace(entity_id="calendar.school", state="on", attributes={})
            adapter._schedule_scan()  # Native state-change listener.
            return {"calendar.school": {"events": [{"summary": "Obsolete event"}]}}
        return {"calendar.school": {"events": [{"summary": "Current event"}]}}

    ha.services.async_register("calendar", "get_events", changing)
    result = await adapter.async_refresh()
    assert calls == 2 and result["complete"] == (changes == 1)
    assert queue._pending == (["Current event"] if changes == 1 else [])
    assert (adapter._retry_cancel is None) == (changes == 1)
    assert not ha.services.calls
    await adapter.async_shutdown()
