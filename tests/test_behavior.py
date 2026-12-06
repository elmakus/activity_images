"""Behavioral tests for the extracted engine without a live Home Assistant.

Fake HA storage, media and AI Task service exercise real generator, cache, queue,
Pillow pipeline and persistence. No real provider calls or existing HA data.
"""
# The HA-free harness deliberately supplies dynamic modules and runtime state.
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalMemberAccess=false
# pyright: reportArgumentType=false
# pyright: reportGeneralTypeIssues=false
from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from enum import IntFlag
from types import SimpleNamespace

import pytest
import pytest_asyncio
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "activity_images"


def _package(name, path=None):
    package = types.ModuleType(name)
    package.__path__ = [str(path)] if path else []
    sys.modules[name] = package
    return package


# Import the real extracted code, avoiding Home Assistant's runtime initializer.
_package("custom_components")
_package("custom_components.activity_images", ROOT)
_package("homeassistant")
_package("homeassistant.core")
_package("homeassistant.exceptions")
_package("homeassistant.helpers")
_package("homeassistant.helpers.storage")
_package("homeassistant.helpers.aiohttp_client")
_package("homeassistant.helpers.entity_registry")
_package("homeassistant.components")
_package("homeassistant.components.media_source")
_package("homeassistant.components.ai_task")
ai_const = _package("homeassistant.components.ai_task.const")
ai_const.AITaskEntityFeature = IntFlag("AITaskEntityFeature", {"GENERATE_IMAGE":4, "SUPPORT_ATTACHMENTS":2})
ir = _package("homeassistant.helpers.issue_registry")
ir.IssueSeverity = SimpleNamespace(WARNING="warning")
ir.async_create_issue = lambda *_args, **_kwargs: None
ir.async_delete_issue = lambda *_args, **_kwargs: None


class MemoryStore:
    def __init__(self, hass, version, key, **kwargs):
        self.hass = hass
        self.key = key
        self.path = hass.config.path(".storage", key)

    async def async_load(self):
        import copy
        return copy.deepcopy(self.hass.saved.get(self.key))

    async def async_save(self, value):
        import copy
        import json
        self.hass.saved[self.key] = copy.deepcopy(value)
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"data": value}), encoding="utf-8")


async def fake_resolve_media(hass, source, _user):
    return SimpleNamespace(path=hass.medias[source], url="")


class MockHA:
    def __init__(self, temp):
        self.base = Path(temp)
        self.data = {}
        self.saved = {}
        self.medias = {}
        self.config = SimpleNamespace(path=self.path)
        self.services = FakeServices(self)
        self.entries = []
        self.config_entries = SimpleNamespace(
            async_entries=lambda *_: self.entries,
            async_forward_entry_setups=self._forward_platforms,
            async_unload_platforms=self._unload_platforms,
            async_update_entry=self._update_entry,
        )
        self.registry = {
            entity: SimpleNamespace(id=f"registry-{entity}", entity_id=entity, name=None,
                                    original_name=entity, disabled_by=None, platform="test",
                                    config_entry_id="test_calendar_entry", domain=entity.split(".", 1)[0])
            for entity in ("calendar.school", "calendar.work", "calendar.test")
        }
        self.forwarded = []
        self.state = "running"
        self._states = {entity: SimpleNamespace(entity_id=entity, state="off", attributes={})
                        for entity in self.registry}
        self.states = SimpleNamespace(get=self._states.get,
                                      async_all=lambda domain: list(self._states.values()))

    def _update_entry(self, entry, **changes):
        for key, value in changes.items():
            setattr(entry, key, value)
        return True

    async def _forward_platforms(self, entry, platforms):
        self.forwarded.append(("load", tuple(platforms)))
        if entry not in self.entries:
            self.entries.append(entry)

    async def _unload_platforms(self, entry, platforms):
        self.forwarded.append(("unload", tuple(platforms)))
        return True

    def path(self, *parts):
        return str(self.base.joinpath(*parts))

    async def async_add_executor_job(self, function, *args):
        return await asyncio.to_thread(function, *args)

    def async_create_task(self, coroutine):
        return asyncio.create_task(coroutine)


class FakeServices:
    def __init__(self, hass):
        self.hass = hass
        self.calls = []
        self.fail = False
        self.response = None
        self.registered = {}

    def async_register(self, domain, service, func, *, schema=None, supports_response=None):
        self.registered[(domain, service)] = (func, schema, supports_response)

    def has_service(self, domain, service):
        return (domain, service) in self.registered

    def async_remove(self, domain, service):
        self.registered.pop((domain, service), None)

    async def async_call(self, domain, service, data, **kwargs):
        if (domain, service) in self.registered:
            func, schema, _supports_response = self.registered[(domain, service)]
            if schema is not None:
                data = schema(data)
            return await func(SimpleNamespace(hass=self.hass, data=data))
        self.calls.append((domain, service, data, kwargs))
        if self.fail:
            raise RuntimeError("Provider unavailable")
        if self.response is not None:
            return self.response
        path = self.hass.base / "source.png"
        picture = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        ImageDraw.Draw(picture).ellipse((25, 25, 100, 100), fill=(240, 50, 20, 255))
        picture.save(path)
        self.hass.medias["media-source://generated/test"] = path
        return {"media_source_id": "media-source://generated/test"}


sys.modules["homeassistant.core"].CoreState = SimpleNamespace(running="running", stopping="stopping")
sys.modules["homeassistant.core"].HomeAssistant = MockHA
class MockHomeAssistantError(Exception):
    def __init__(self, *args, translation_domain=None, translation_key=None, translation_placeholders=None):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders

sys.modules["homeassistant.exceptions"].HomeAssistantError = MockHomeAssistantError
sys.modules["homeassistant.exceptions"].ServiceValidationError = type("ServiceValidationError", (sys.modules["homeassistant.exceptions"].HomeAssistantError,), {})
sys.modules["homeassistant.helpers.storage"].Store = MemoryStore
sys.modules["homeassistant.components.media_source"].async_resolve_media = fake_resolve_media
sys.modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = lambda hass: None
sys.modules["homeassistant.helpers.entity_registry"].async_get = lambda hass: SimpleNamespace(
    entities=hass.registry, async_get=hass.registry.get,
)
sys.modules["homeassistant.helpers.entity_registry"].async_entries_for_config_entry = (
    lambda registry, config_entry_id: [entry for entry in registry.entities.values()
                                        if entry.config_entry_id == config_entry_id]
)

cache_module = importlib.import_module("custom_components.activity_images.image_cache")
engine_module = importlib.import_module("custom_components.activity_images.engine")
queue_module = importlib.import_module("custom_components.activity_images.image_queue")
generated_module = importlib.import_module("custom_components.activity_images.generated_image")
const_module = importlib.import_module("custom_components.activity_images.const")
prompts_module = importlib.import_module("custom_components.activity_images.prompts")


@pytest.fixture
def ha(tmp_path):
    return MockHA(tmp_path)


@pytest_asyncio.fixture
async def configured(ha):
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    engine = engine_module.ActivityImageGenerator(
        ha, cache, {const_module.CONF_AI_ENTITY: "ai_task.mock"}
    )
    return cache, engine


def test_normalizer_polish_german_accents():
    assert cache_module.normalize_title(" Żółć, odkurzanie! ") == "zołc odkurzanie"
    assert cache_module.normalize_title("GRÜN / grün") == "grun grun"


@pytest.mark.asyncio
async def test_cache_dedup_and_disk_persistence(ha):
    path = ha.base / "www/activity_images/existing.png"
    path.parent.mkdir(parents=True)
    Image.new("RGBA", (10, 10), "red").save(path)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Odkurzanie!", "/local/activity_images/existing.png")
    assert await cache.async_find("odkurzanie") == "/local/activity_images/existing.png"
    restored = cache_module.ActivityImageCache(ha)
    await restored.async_setup()
    assert await restored.async_find("ODKURZANIE") == "/local/activity_images/existing.png"


@pytest.mark.asyncio
async def test_cache_rejects_missing_file(ha):
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Sprzątanie", "/local/activity_images/missing.png")
    assert await cache.async_find("Sprzątanie") is None
    assert "sprzatanie" not in cache._entries


@pytest.mark.asyncio
async def test_similar_matching_not_different_task(ha):
    path = ha.base / "www/activity_images/icon.png"
    path.parent.mkdir(parents=True)
    Image.new("RGBA", (5, 5)).save(path)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Pokój dziecięcy", "/local/activity_images/icon.png")
    assert await cache.async_find("Pokój dziecięcy!") is not None
    assert await cache.async_find("Pranie samochodu") is None


@pytest.mark.asyncio
async def test_cache_has_no_capacity_eviction(ha, monkeypatch):
    monkeypatch.setattr(cache_module, "RECOMMENDED_LIBRARY_SIZE", 2)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    names = ("a", "b", "c")
    for name in names:
        path = ha.base / f"www/activity_images/{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", (5, 5)).save(path)
        await cache.async_remember(name, f"/local/activity_images/{name}.png")
        await asyncio.sleep(0.005)
    assert len(cache._entries) == 3
    assert all((ha.base / f"www/activity_images/{n}.png").exists() for n in names)


@pytest.mark.asyncio
async def test_generate_real_png_thumbnail_and_qa(ha, configured):
    cache, engine = configured
    output = await engine.async_generate("Odkurzanie")
    assert output["reused"] is False
    assert output["image_url"].startswith("/local/activity_images/")
    filename = output["image_url"].split("/")[-1].split("?")[0]
    folder = ha.base / "www/activity_images"
    with Image.open(folder / filename) as png:
        assert png.format == "PNG"
        assert png.mode == "RGBA"
        assert png.height == 512
    assert (folder / filename.replace(".png", "_thumb.webp")).is_file()
    assert (folder / filename.replace(".png", "_qa.webp")).is_file()
    assert len(ha.services.calls) == 1
    again = await engine.async_generate("odkurzanie")
    assert again["reused"] is True
    assert len(ha.services.calls) == 1


@pytest.mark.asyncio
async def test_force_regeneration(ha, configured):
    cache, engine = configured
    first = await engine.async_generate("Odkurzanie")
    old = ha.base / "www" / first["image_url"].split("?", 1)[0].removeprefix("/local/")
    original = old.read_bytes()
    await cache.async_remember("Alias", first["image_url"])
    result = await engine.async_generate("Odkurzanie", force=True)
    assert result["reused"] is False
    assert result["image_url"].split("?", 1)[0] != first["image_url"].split("?", 1)[0]
    assert old.read_bytes() == original
    assert cache.exact("Alias") == first["image_url"]
    assert cache.exact("Odkurzanie") == result["image_url"]
    assert len(ha.services.calls) == 2
    assert ha.services.calls[0][2]["task_name"] == ha.services.calls[1][2]["task_name"]
    assert len(ha.services.calls[0][2]["task_name"].removeprefix("activity_image_")) == 16


@pytest.mark.asyncio
async def test_reference_and_shared_activity_prompt(ha, configured):
    cache, engine = configured
    engine.settings[const_module.CONF_REFERENCE_MEDIA_ID] = "media-source://media_source/local/reference.png"
    result = await engine.async_generate("Pokój Hani")
    payload = ha.services.calls[-1][2]
    assert "isometric" not in payload["instructions"].lower()
    assert "glossy" in payload["instructions"].lower()
    assert "Design first for immediate recognition at 25 px." in payload["instructions"]
    assert payload["attachments"] == [{"media_content_id": "media-source://media_source/local/reference.png", "media_content_type": ""}]
    assert result["image_url"].startswith("/local/")


@pytest.mark.asyncio
async def test_provider_missing_image_error(ha, configured):
    cache, engine = configured
    ha.services.response = {}
    with pytest.raises(ValueError, match="local media-source image ID"):
        await engine.async_generate("Niewykonalne")


@pytest.mark.asyncio
async def test_provider_failure_does_not_write_cache(ha, configured):
    cache, engine = configured
    ha.services.fail = True
    with pytest.raises(RuntimeError, match="unavailable"):
        await engine.async_generate("Awaria")
    assert await cache.async_find("Awaria") is None


@pytest.mark.asyncio
async def test_concurrent_calls_use_one_generation(ha, configured):
    cache, engine = configured
    a, b = await asyncio.gather(
        engine.async_generate("Odkurzanie"), engine.async_generate("Odkurzanie")
    )
    assert {a["reused"], b["reused"]} == {True, False}
    assert len(ha.services.calls) == 1


@pytest.mark.asyncio
async def test_queue_dedupe_persistence_and_cancellation(ha, configured, monkeypatch):
    _, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(queue, "_kick", lambda: None)
    await queue.async_setup()
    accepted = await queue.async_enqueue(["Odkurzanie", "odkurzanie!", "Mycie"])
    assert accepted == ["Odkurzanie", "Mycie"]
    assert queue.status()["pending"] == accepted
    reloaded = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(reloaded, "_kick", lambda: None)
    await reloaded.async_setup()
    assert reloaded.status()["pending"] == accepted
    assert await reloaded.async_cancel(["Odkurzanie"]) == 1
    assert reloaded.status()["pending"] == ["Mycie"]
    assert await reloaded.async_enqueue(["Odkurzanie"]) == ["Odkurzanie"]


@pytest.mark.asyncio
async def test_queue_processes_jobs(ha, configured):
    _, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup()
    await queue.async_enqueue(["Pranie", "Mycie auta"])
    await asyncio.wait_for(queue._worker, 5)
    assert not queue.status()["pending"]
    assert not queue.status()["failed"]
    assert len(ha.services.calls) == 2
    await queue.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent_failure", [False, True])
@pytest.mark.parametrize("has_waiting", [False, True])
async def test_waiting_work_after_completed_job_save_fails(ha, configured, monkeypatch, persistent_failure, has_waiting):
    cache, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup(start_worker=False)
    first, waiting = "Pottery", "Cycling"
    await queue.async_enqueue([first, waiting] if has_waiting else [first])
    save = queue._store.async_save
    failures = 0

    async def save_jobs(data):
        nonlocal failures
        if data["jobs"][0]["state"] == "completed" and (persistent_failure or not failures):
            failures += 1
            raise OSError("Queue storage unavailable")
        await save(data)

    with monkeypatch.context() as patcher:
        patcher.setattr(queue._store, "async_save", save_jobs)
        queue.start()
        if persistent_failure:
            with pytest.raises(OSError, match="Queue storage unavailable"):
                await asyncio.wait_for(queue._worker, 5)
            assert failures == 2
            assert queue.status()["pending"] == ([waiting] if has_waiting else [])
            assert cache.exact(waiting) is None
            assert len(ha.services.calls) == 1
        else:
            await asyncio.wait_for(queue._worker, 5)
            assert failures == 1
            assert queue.status()["pending"] == []
            if has_waiting:
                assert cache.exact(waiting)
            assert len(ha.services.calls) == (2 if has_waiting else 1)
            saved = await queue._store.async_load()
            assert saved["jobs"][0]["state"] == "completed"
            assert saved["pending"] == []
    assert cache.exact(first)
    assert queue.status()["jobs"][0]["state"] == "completed"
    await queue.async_shutdown()


@pytest.mark.asyncio
async def test_queue_provider_error_persists(ha, configured):
    _, engine = configured
    ha.services.fail = True
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup()
    await queue.async_enqueue(["Niepowodzenie"])
    await asyncio.wait_for(queue._worker, 5)
    assert len(queue.status()["failed"]) == 1
    # Terminal errors are recorded, not retried again after a cooldown/restart.
    assert queue.status()["pending"] == []
    assert len(ha.services.calls) == 1
    await queue.async_shutdown()
    restored = queue_module.ActivityImageQueue(ha, engine)
    restored._kick = lambda: None
    await restored.async_setup()
    assert restored.status()["pending"] == []
    assert len(restored.status()["failed"]) == 1
    assert await restored.async_enqueue(["Niepowodzenie"]) == []
    assert await restored.async_clear_errors() == 1
    assert await restored.async_enqueue(["Niepowodzenie"]) == ["Niepowodzenie"]
    await restored.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("slot_present", [True, False])
async def test_queue_shutdown_blocks_interrupted_attempt_but_keeps_untouched_pending(ha, configured, monkeypatch, slot_present):
    _, engine = configured
    started = asyncio.Event()

    async def wait_for_provider(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ha.services, "async_call", wait_for_provider)
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup()
    await queue.async_enqueue(["Poczekaj", "Untouched pending"])
    await asyncio.wait_for(started.wait(), 2)
    assert queue.status()["current"] == "Poczekaj"
    await queue.async_shutdown()
    restored = queue_module.ActivityImageQueue(ha, engine)
    await restored.async_setup(start_worker=False)
    assert restored.status()["pending"] == ["Untouched pending"]
    assert "poczekaj" in restored._retry_blocked
    assert restored._jobs[0]["state"] == "interrupted"

    assert await restored.async_retry(title="POCZEKAJ") == {"queued": ["POCZEKAJ"]}
    retry_id = restored._background("POCZEKAJ")["id"]
    assert retry_id != restored._jobs[0]["id"]
    await restored.async_shutdown()

    if not slot_present:
        # An earlier reload may already have written the retry row without its waiting slot.
        saved = await restored._store.async_load()
        saved["pending"].remove("POCZEKAJ")
        await restored._store.async_save(saved)
    waiting = queue_module.ActivityImageQueue(ha, engine)
    await waiting.async_setup(start_worker=False)
    if slot_present:
        assert waiting.status()["pending"] == ["Untouched pending", "POCZEKAJ"]
        assert waiting._job(retry_id)["state"] == "pending"
        assert await waiting.async_cancel(["Poczekaj"]) == 1
        assert waiting._job(retry_id)["state"] == "cancelled"
    else:
        assert waiting.status()["pending"] == ["Untouched pending"]
        assert waiting._job(retry_id)["state"] == "interrupted"
    assert await waiting.async_enqueue(["Poczekaj"]) == []
    assert await waiting.async_retry(title="Poczekaj") == {"queued": ["Poczekaj"]}
    await waiting.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting_for_queue", [False, True])
@pytest.mark.parametrize("queue_write_failure", [False, True])
async def test_unload_during_candidate_save_preserves_review(ha, configured, monkeypatch, waiting_for_queue, queue_write_failure):
    cache, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup()
    started, release = asyncio.Event(), asyncio.Event()
    save = cache._store.async_save

    async def finish_save(data):
        started.set()
        await release.wait()
        await save(data)

    monkeypatch.setattr(cache._store, "async_save", finish_save)
    queue_save = queue._store.async_save
    queue_failures = 0

    async def save_queue(data):
        nonlocal queue_failures
        if queue_write_failure and not queue_failures and data["jobs"][0]["state"] == "review":
            queue_failures += 1
            raise OSError("Queue storage unavailable")
        await queue_save(data)

    monkeypatch.setattr(queue._store, "async_save", save_queue)
    job = await queue.async_candidate("Pottery")
    await asyncio.wait_for(started.wait(), 5)
    if waiting_for_queue:
        await queue._lock.acquire()
        release.set()
        async with engine._lock:
            # The image is saved but its job still needs the queue lock.
            asyncio.get_running_loop().call_soon(queue._lock.release)
    else:
        asyncio.get_running_loop().call_soon(release.set)
    await queue.async_shutdown()
    assert queue_failures == int(queue_write_failure)

    restored = queue_module.ActivityImageQueue(ha, engine)
    await restored.async_setup()
    assert restored._job(job["id"])["state"] == "review"
    assert restored.status()["pending"] == []
    result = restored.candidate_url(job["id"])
    assert result and (ha.base / "www" / result.split("?", 1)[0].removeprefix("/local/")).is_file()
    assert cache.exact("Pottery") is None
    assert (await restored.async_accept(job["id"]))["state"] == "accepted"
    assert cache.exact("Pottery") == result
    assert len(ha.services.calls) == 1
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_invalid_filename_rejected(ha):
    with pytest.raises(ValueError, match="Unsafe"):
        await generated_module.async_save_generated_image(
            ha, "media-source://generated/test", "../escape"
        )


@pytest.mark.asyncio
async def test_batch_lookup_updates_cache_once(ha):
    path = ha.base / "www/activity_images/same.png"
    path.parent.mkdir(parents=True)
    Image.new("RGBA", (5, 5)).save(path)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Odkurzanie", "/local/activity_images/same.png")
    await cache.async_remember("Sprzątanie", "/local/activity_images/same.png")
    writes = 0
    original_save = cache._async_save

    async def count_writes():
        nonlocal writes
        writes += 1
        await original_save()

    cache._async_save = count_writes
    found = await cache.async_find_many(["Odkurzanie", "Sprzątanie"])
    assert len(found) == 2
    assert writes == 0
    for entry in cache._entries.values():
        entry["last_used_at"] = 0
    assert len(await cache.async_find_many(["Odkurzanie", "Sprzątanie"])) == 2
    assert writes == 1
    assert len(await cache.async_find_many(["Odkurzanie", "Sprzątanie"])) == 2
    assert writes == 1


@pytest.mark.asyncio
async def test_cancel_running_does_not_cancel_active_job(ha, configured, monkeypatch):
    _, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(queue, "_kick", lambda: None)
    await queue.async_setup()
    await queue.async_enqueue(["Active", "Waiting"])
    queue._current = "Active"
    assert await queue.async_cancel(["Active", "Waiting"]) == 1
    assert queue.status()["pending"] == ["Active"]


@pytest.mark.asyncio
async def test_legacy_cooldown_is_ignored(ha, configured, monkeypatch):
    _, engine = configured
    ha.saved["activity_images_jobs"] = {"next_run": "not-a-number", "pending": []}
    queue = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(queue, "_kick", lambda: None)
    await queue.async_setup()
    assert queue.status()["next_run_at"] is None


def test_opaque_background_is_rejected_without_publishing(ha):
    from io import BytesIO

    image = Image.new("RGB", (128, 128), (255, 0, 255))
    ImageDraw.Draw(image).ellipse((30, 30, 98, 98), fill=(25, 90, 180))
    raw = BytesIO()
    image.save(raw, format="PNG")
    target = ha.base / "www/activity_images/opaque.png"
    with pytest.raises(generated_module.ImageTransparencyError, match="without a transparent background"):
        generated_module._process(raw.getvalue(), target)
    assert not target.parent.exists()


@pytest.mark.asyncio
async def test_media_response_without_file_is_rejected(ha, configured):
    _, engine = configured
    ha.services.response = {"url": "/api/media_source/proxy/bad-token"}
    with pytest.raises(ValueError, match="local media-source image ID"):
        await engine.async_generate("Malformed URL")


def test_unabridged_normal_activity_prompt_and_no_room_variant():
    isolated = prompts_module.build_activity_image_instructions("Posprzątaj zabawki")
    room = prompts_module.build_activity_image_instructions("Pokój Hani")
    assert "chroma-key" not in isolated
    assert "chroma-key" not in room
    assert "isometric" not in room
    assert "isometric" not in isolated
    assert isolated.split("Posprzątaj zabawki", 1)[-1] == room.split("Pokój Hani", 1)[-1]
    assert "genuine alpha-channel transparency" in isolated.lower()
    assert "drawn checkerboard" in isolated.lower()


@pytest.mark.asyncio
async def test_selective_resolve_matches_original_calendar_contract(ha, configured, monkeypatch):
    cache, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(queue, "_kick", lambda: None)
    await queue.async_setup()
    path = ha.base / "www/activity_images/known.png"
    path.parent.mkdir(parents=True)
    Image.new("RGBA", (40, 30)).save(path)
    await cache.async_remember("Znane", "/local/activity_images/known.png")
    images, added = await queue.async_resolve_activity_images(
        ["Znane", "Historyczne", "Nowe", "Nowe"], enqueue_titles=["Nowe"]
    )
    assert images == {"Znane": "/local/activity_images/known.png"}
    assert added == ["Nowe"]
    assert queue.status()["pending"] == ["Nowe"]
    images, added = await queue.async_resolve_activity_images(
        ["Historyczne"], enqueue_titles=[]
    )
    assert images == {} and added == []
    resolved = await queue.async_resolve(["Znane"], enqueue_missing=False)
    assert resolved["image_metadata"]["Znane"] == {"width": 40, "height": 30}
    assert resolved["queue_size"] == 1


@pytest.mark.asyncio
async def test_failed_job_is_not_implicitly_retried(ha, configured):
    _, engine = configured
    ha.services.fail = True
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup()
    await queue.async_enqueue(["Pozniej"])
    await asyncio.wait_for(queue._worker, 5)
    assert queue.status()["pending"] == []
    assert queue.status()["next_run_at"] is None
    assert len(queue.status()["failed"]) == 1
    assert await queue.async_enqueue(["Pozniej"]) == []
    ha.services.fail = False
    assert await queue.async_clear_errors() == 1
    assert await queue.async_enqueue(["Pozniej"]) == ["Pozniej"]
    # Let the new job run: a manual clear makes one fresh cycle possible.
    if queue._worker and not queue._worker.done():
        await asyncio.wait_for(queue._worker, 5)
    else:
        await queue._run()
    assert queue.status()["pending"] == []
    assert queue.status()["failed"] == {}
    await queue.async_shutdown()


@pytest.mark.asyncio
async def test_legacy_home_tasks_image_urls_still_resolve(ha):
    """The original cache accepted legacy local Home Tasks pictures."""
    source = ha.base / "www/home_tasks/legacy.png"
    source.parent.mkdir(parents=True)
    Image.new("RGBA", (32, 32), (20, 40, 60, 255)).save(source)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Stare zadanie", "/local/home_tasks/legacy.png")
    assert await cache.async_find("Stare zadanie") == "/local/home_tasks/legacy.png"


@pytest.mark.asyncio
async def test_external_image_url_resolves_without_network(ha):
    """The original fork accepted external URLs from already-linked tasks."""
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Zajecia", "https://example.com/icon.png")
    assert await cache.async_find("Zajecia") == "https://example.com/icon.png"


@pytest.mark.asyncio
async def test_disable_fuzzy_cache_lookup_without_disabling_exact_match(ha):
    source = ha.base / "www/activity_images/test.png"
    source.parent.mkdir(parents=True)
    Image.new("RGBA", (32, 32)).save(source)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Odkurzanie pokoju", "/local/activity_images/test.png")
    assert await cache.async_find("Odkurzanie pokoj", similar=False) is None
    assert await cache.async_find("ODKURZANIE POKOJU", similar=False) is not None
    assert await cache.async_find("Odkurzanie pokoj") is not None


@pytest.mark.asyncio
async def test_forget_by_url_preserves_external_references(ha):
    source = ha.base / "www/activity_images/keep.png"
    source.parent.mkdir(parents=True)
    Image.new("RGBA", (32, 32)).save(source)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Pierwsze", "/local/activity_images/keep.png")
    await cache.async_remember("Drugie", "/local/activity_images/keep.png")
    assert cache.references_url("/local/activity_images/keep.png?v=123")
    await cache.async_forget_url("/local/activity_images/keep.png?v=456")
    assert not cache.references_url("/local/activity_images/keep.png")
    assert source.is_file()


@pytest.mark.asyncio
async def test_new_storage_namespace_keeps_old_home_tasks_data_unchanged(ha):
    import copy
    original = {"entries": {"old": {"image_url": "https://example.com/icon.png"}}}
    ha.saved["home_tasks_image_cache"] = copy.deepcopy(original)
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    await cache.async_remember("Nowe", "https://example.com/new.png")
    assert ha.saved["home_tasks_image_cache"] == original
    assert "activity_images_image_cache" in ha.saved


@pytest.mark.asyncio
async def test_recovery_from_malformed_cache_metadata(ha):
    ha.saved["activity_images_image_cache"] = {
        "entries": {
            "test": {
                "title": "Test", "image_url": "https://example.com/test.png",
                "last_used_at": "not-a-number",
            }
        },
        "canvas_normalization_version": 2,
    }
    cache = cache_module.ActivityImageCache(ha)
    await cache.async_setup()
    assert cache._entries["test"]["last_used_at"] == 0
    assert await cache.async_find("test") == "https://example.com/test.png"


@pytest.mark.asyncio
async def test_explicit_generation_always_calls_provider(ha, configured):
    _, engine = configured
    first = await engine.async_generate("Rozwijanie")
    second = await engine.async_generate_activity_image("Rozwijanie")
    assert isinstance(second, str) and second.startswith("/local/activity_images/")
    assert second != first["image_url"]
    assert len(ha.services.calls) == 2


@pytest.mark.asyncio
async def test_existing_image_normalizer_creates_derived_files(ha):
    source = ha.base / "www/activity_images/legacy.png"
    source.parent.mkdir(parents=True)
    image = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    ImageDraw.Draw(image).rectangle((20, 20, 60, 60), fill=(25, 150, 80, 255))
    image.save(source)
    stamp = await ha.async_add_executor_job(
        generated_module.normalize_existing_generated_image, source
    )
    assert stamp > 0
    with Image.open(source) as rendered:
        assert rendered.height == 512
    assert source.with_name("legacy_thumb.webp").exists()
    assert source.with_name("legacy_qa.webp").exists()


@pytest.mark.asyncio
async def test_cancelling_failed_retry_preserves_block_after_reload(ha, configured):
    cache, engine = configured
    ha.saved["activity_images_jobs"] = {
        "failed": {"powtorka": "Network unavailable", "other": "Earlier failure"},
    }
    queue = queue_module.ActivityImageQueue(ha, engine)
    await queue.async_setup(start_worker=False)
    assert await queue.async_retry(title="Powtorka") == {"queued": ["Powtorka"]}
    assert await queue.async_cancel(["Powtorka", "Other"]) == 1
    assert not queue.status()["pending"]
    assert queue.status()["jobs"][-1]["state"] == "cancelled"
    assert await queue.async_enqueue(["POWTORKA!"]) == []
    await queue.async_shutdown()

    restored = queue_module.ActivityImageQueue(ha, engine)
    await restored.async_setup()
    assert restored.status()["failed"]["other"] == "Earlier failure"
    assert await restored.async_enqueue(["Powtorka", "Other"]) == []
    with pytest.raises(engine_module.GenerationSuppressed, match="explicit retry"):
        await restored.async_generate_direct("Powtorka")
    assert not ha.services.calls
    assert await restored.async_retry(title="Powtorka") == {"queued": ["Powtorka"]}
    await asyncio.wait_for(restored._worker, 5)
    assert len(ha.services.calls) == 1
    assert cache.exact("Powtorka")
    assert "Powtorka" not in restored.status()["retry_blocked"]
    assert restored.status()["failed"] == {"other": "Earlier failure"}
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_engine_429_retries_provider_three_total_calls_only(ha, configured, monkeypatch):
    """End-to-end fake AI provider: cache and processing happen once after retries."""
    from custom_components.activity_images import retry as retry_module

    async def instant_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", instant_sleep)
    cache, engine = configured
    original_call = ha.services.async_call
    requests = 0

    class Http429(Exception):
        status = 429
        headers = {"Retry-After": "1"}

    async def flaky_call(*args, **kwargs):
        nonlocal requests
        requests += 1
        if requests <= 2:
            raise Http429("Rate limited")
        return await original_call(*args, **kwargs)

    monkeypatch.setattr(ha.services, "async_call", flaky_call)
    out = await engine.async_generate("Test retry generator")
    assert requests == 3
    assert out["reused"] is False
    assert (ha.base / "www" / out["image_url"].split("?", 1)[0].removeprefix("/local/")).exists()
    await engine.async_generate("Test retry generator")
    assert requests == 3
    assert await cache.async_find("Test retry generator") == out["image_url"]


@pytest.mark.asyncio
async def test_engine_401_does_not_retry_or_cache(ha, configured, monkeypatch):
    from custom_components.activity_images import retry as retry_module

    async def instant_sleep(_seconds):
        raise AssertionError("No delay or retry expected for 401")

    monkeypatch.setattr(retry_module.asyncio, "sleep", instant_sleep)
    cache, engine = configured
    requests = 0

    class Http401(Exception):
        status = 401

    async def permanent(*args, **kwargs):
        nonlocal requests
        requests += 1
        raise Http401("Invalid provider token")

    monkeypatch.setattr(ha.services, "async_call", permanent)
    with pytest.raises(Http401):
        await engine.async_generate("Test permanent error")
    assert requests == 1
    assert await cache.async_find("Test permanent error") is None


# Isolated integration-entrypoint tests: exercise the actual public HA service
# registrations with a fake HA service registry, without touching the user's HA.
def _load_integration_entrypoint():
    import importlib.util

    import probatio as vol

    if "homeassistant.config_entries" not in sys.modules:
        _package("homeassistant.config_entries")
    if "homeassistant.exceptions" not in sys.modules:
        _package("homeassistant.exceptions")
    if "homeassistant.helpers.config_validation" not in sys.modules:
        _package("homeassistant.helpers.config_validation")
    core = sys.modules["homeassistant.core"]
    core.ServiceCall = SimpleNamespace
    core.callback = lambda func: func
    if "homeassistant.helpers.start" not in sys.modules:
        _package("homeassistant.helpers.start")

    def at_started(hass, listener):
        listener(hass)
        return lambda: None

    sys.modules["homeassistant.helpers.start"].async_at_started = at_started
    if "homeassistant.helpers.event" not in sys.modules:
        _package("homeassistant.helpers.event")
    sys.modules["homeassistant.helpers.event"].async_track_state_change_event = (
        lambda hass, ids, listener: lambda: None
    )
    sys.modules["homeassistant.helpers.event"].async_track_time_interval = (
        lambda hass, listener, interval: lambda: None
    )
    sys.modules["homeassistant.helpers.event"].async_call_later = (
        lambda hass, delay, listener: asyncio.get_running_loop().call_later(
            delay, listener, None
        ).cancel
    )
    if "homeassistant.util" not in sys.modules:
        _package("homeassistant.util")
    if "homeassistant.util.dt" not in sys.modules:
        _package("homeassistant.util.dt")
    from datetime import UTC, datetime
    sys.modules["homeassistant.util.dt"].now = lambda: datetime.now(UTC)
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]
    if "homeassistant.helpers.entity_registry" not in sys.modules:
        _package("homeassistant.helpers.entity_registry")
    sys.modules["homeassistant.helpers.entity_registry"].async_get = lambda hass: SimpleNamespace(
        entities=hass.registry, async_get=hass.registry.get,
    )
    sys.modules["homeassistant.helpers.entity_registry"].async_entries_for_config_entry = (
        lambda registry, config_entry_id: [entry for entry in registry.entities.values()
                                            if entry.config_entry_id == config_entry_id]
    )
    core.SupportsResponse = SimpleNamespace(OPTIONAL="optional")
    sys.modules["homeassistant.config_entries"].ConfigEntry = object
    if not hasattr(sys.modules["homeassistant.exceptions"], "HomeAssistantError"):
        sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
    if "homeassistant.helpers.service" not in sys.modules:
        _package("homeassistant.helpers.service")
    sys.modules["homeassistant.helpers.service"].async_register_admin_service = (
        lambda hass, domain, service, func, **kwargs: hass.services.async_register(domain, service, func, **kwargs)
    )
    validation = sys.modules["homeassistant.helpers.config_validation"]
    validation.string = str
    validation.boolean = vol.Boolean()
    validation.ensure_list = lambda value: value if isinstance(value, list) else [value]
    validation.config_entry_only_config_schema = lambda domain: lambda config: config
    spec = importlib.util.spec_from_file_location(
        "custom_components.activity_images._entrypoint_test", ROOT / "__init__.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    async def no_manager(hass):
        pass
    mod._async_register_manager = no_manager
    mod._async_remove_manager = lambda hass: None
    return mod


class MockConfigEntry:
    def __init__(self):
        self.entry_id = "single_config_entry"
        self.data = {const_module.CONF_AI_ENTITY: "ai_task.mock"}
        self.options = {}
        self.runtime_data = None
        self.callbacks = []

    def add_update_listener(self, listener):
        return lambda: None

    def async_on_unload(self, callback):
        self.callbacks.append(callback)


@pytest.mark.asyncio
async def test_actions_register_once_in_setup_before_config_entry(ha, configured):
    integration = _load_integration_entrypoint()
    assert await integration.async_setup(ha, {})
    assert len(ha.services.registered) == 8
    for name in ("generate_image", "resolve_images", "queue_status",
                 "cancel_queued", "clear_errors", "forget_image",
                 "refresh_calendars"):
        assert ha.services.has_service("activity_images", name)
    with pytest.raises(sys.modules["homeassistant.exceptions"].HomeAssistantError,
                       match="not configured"):
        await ha.services.async_call("activity_images", "queue_status", {})

    entry = MockConfigEntry()
    assert await integration.async_setup_entry(ha, entry)
    assert entry.runtime_data is not None
    assert entry.runtime_data.cache is not None
    assert len(ha.services.registered) == 8
    first = await ha.services.async_call(
        "activity_images", "generate_image", {"title": "Green Waste Collection"}
    )
    assert first["reused"] is False
    assert first["qa_url"].endswith("_qa.webp")
    again = await ha.services.async_call(
        "activity_images", "generate_image", {"title": "Green Waste Collection"}
    )
    assert again["reused"] is True
    assert len(ha.services.calls) == 1

    lookup = await ha.services.async_call(
        "activity_images", "resolve_images",
        {"titles": ["Green Waste Collection", "Different Event"]}
    )
    assert lookup["images"] == {"Green Waste Collection": first["image_url"]}
    assert lookup["queued"] == []
    assert lookup["image_metadata"]["Green Waste Collection"]["height"] == 512
    assert lookup["queue_size"] == 0

    status = await ha.services.async_call("activity_images", "queue_status", {})
    assert status["pending"] == []
    assert status["failed"] == {}

    with pytest.raises(sys.modules["homeassistant.exceptions"].HomeAssistantError,
                       match="Specify a title"):
        await ha.services.async_call("activity_images", "forget_image", {})
    removed = await ha.services.async_call(
        "activity_images", "forget_image", {"title": "Green Waste Collection"}
    )
    assert removed == {"removed": 1}
    assert await entry.runtime_data.cache.async_find("Green Waste Collection") is None
    assert (ha.base / "www" / first["image_url"].split("?", 1)[0].removeprefix("/local/")).is_file()

    assert await integration.async_unload_entry(ha, entry)
    assert len(ha.services.registered) == 8
    assert entry.runtime_data is None
    with pytest.raises(sys.modules["homeassistant.exceptions"].HomeAssistantError,
                       match="not configured"):
        await ha.services.async_call("activity_images", "queue_status", {})


@pytest.mark.asyncio
async def test_actions_queue_and_validate_request_limits(ha, monkeypatch):
    import probatio as vol

    integration = _load_integration_entrypoint()
    assert await integration.async_setup(ha, {})
    # Disable automatic worker kickoff to inspect queued data deterministically.
    monkeypatch.setattr(queue_module.ActivityImageQueue, "_kick", lambda self: None)
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    queue = entry.runtime_data.queue
    result = await ha.services.async_call(
        "activity_images", "resolve_images",
        {"titles": ["Jazz", "Jazz", "Turnen"], "enqueue_missing": True}
    )
    assert result["queued"] == ["Jazz", "Turnen"]
    assert result["queue_size"] == 2

    cancel = await ha.services.async_call(
        "activity_images", "cancel_queued", {"titles": ["Jazz"]}
    )
    assert cancel == {"cancelled": 1}
    assert queue.status()["pending"] == ["Turnen"]
    queue._failed["turnen"] = "Mock failure"
    assert await ha.services.async_call("activity_images", "clear_errors", {}) == {"cleared": 1}
    assert queue.status()["failed"] == {}

    with pytest.raises(vol.MultipleInvalid):
        await ha.services.async_call(
            "activity_images", "resolve_images",
            {"titles": [f"Activity {i}" for i in range(65)]}
        )
    with pytest.raises(vol.MultipleInvalid):
        await ha.services.async_call(
            "activity_images", "generate_image", {"title": "x" * 256}
        )
    await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_unload_and_reconfigure_keep_services_and_cached_images(ha):
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    first = await ha.services.async_call(
        "activity_images", "generate_image", {"title": "Jazz Class"}
    )
    assert first["reused"] is False
    await integration.async_unload_entry(ha, entry)
    assert ha.services.has_service("activity_images", "resolve_images")
    entry.options = {const_module.CONF_REFERENCE_MEDIA_ID: "media-source://media_source/local/style.png"}
    await integration.async_setup_entry(ha, entry)
    assert entry.runtime_data.generator.settings[const_module.CONF_REFERENCE_MEDIA_ID].endswith("style.png")
    second = await ha.services.async_call(
        "activity_images", "generate_image", {"title": "Jazz Class"}
    )
    assert second["reused"] is True
    assert len(ha.services.calls) == 1
    assert len(ha.services.registered) == 8
    await integration.async_unload_entry(ha, entry)


def _calendar_test_setup(ha, configured, monkeypatch, events, *,
                         enabled=False, calendars=("calendar.school",)):
    integration = _load_integration_entrypoint()
    from custom_components.activity_images.calendar_adapter import (
        ActivityCalendarAdapter,
    )

    cache, engine = configured
    queue = queue_module.ActivityImageQueue(ha, engine)
    monkeypatch.setattr(queue, "_kick", lambda: None)

    async def fake_calendar_service(call):
        return events

    ha.services.async_register("calendar", "get_events", fake_calendar_service)
    settings = {
        const_module.CONF_CALENDARS: list(calendars),
        const_module.CONF_LOOKAHEAD_DAYS: 30,
        const_module.CONF_AUTO_GENERATE: enabled,
        const_module.CALENDAR_BINDINGS: {entity: ha.registry[entity].id if entity in ha.registry else None
                                         for entity in calendars},
    }
    engine.settings.update(settings)
    adapter = ActivityCalendarAdapter(ha, cache, queue, engine.settings)
    return adapter, queue, integration


def test_calendar_rules_escaped_for_js_regex():
    _load_integration_entrypoint()
    import re

    from custom_components.activity_images.calendar_adapter import escape_event_title
    samples = [
        "Dentist (Hanna) + checkup?",
        "Escape [square] {braces} .*",
        r"Windows\home & kids | family",
        "Green Waste Collection",
        "Pfadi – Musikschule",
    ]
    for title in samples:
        escaped = escape_event_title(title)
        assert re.fullmatch(escaped, title)
        assert re.fullmatch(escaped, "Not " + title) is None
    assert escape_event_title("Green Waste Collection") == "Green Waste Collection"


@pytest.mark.asyncio
async def test_calendar_adapter_reads_opt_in_events_and_reuses_cache(ha, configured, monkeypatch):
    cache, _engine = configured
    img = ha.base / "www/activity_images/known.png"
    img.parent.mkdir(parents=True)
    Image.new("RGBA", (40, 30)).save(img)
    await cache.async_remember(
        "Green Waste Collection", "/local/activity_images/known.png"
    )
    data = {
        "calendar.school": {"events": [
            {"summary": "Green Waste Collection", "start": "2026-11-10"},
            {"summary": "Green Waste Collection", "start": "2026-11-17"},
            {"summary": "Dentist (Hanna) + checkup?", "start": "2026-11-11"},
            {"summary": "", "start": "2026-11-11"},
            {"summary": "Cancelled", "status": "cancelled"},
        ]},
        "calendar.work": {"events": [
            {"summary": "Green Waste Collection", "start": "2026-11-19"},
            {"summary": "Lunch", "start": "2026-11-20"},
        ]},
    }
    adapter, queue, _integration = _calendar_test_setup(
        ha, configured, monkeypatch, data,
        calendars=("calendar.school", "calendar.work"),
    )
    seen = []
    adapter.add_listener(lambda: seen.append(dict(adapter.images)))
    result = await adapter.async_refresh()
    assert result["tracked_titles"] == 4  # Counts calendar/title pairs, not unique titles.
    assert result["images"] == 1
    assert result["automatic_generation"] is False
    assert queue.status()["pending"] == []
    assert adapter.images == {
        "Green Waste Collection": "/local/activity_images/known.png"
    }
    assert len(seen) == 1
    rules = adapter.rules
    assert len(rules) == 4  # One image & fallback on each selected calendar.
    assert len([r for r in rules if r.get("label_type") == "image"]) == 2
    assert all(r["entity"].startswith("calendar.") for r in rules)
    assert all(r.get("blocklist") != "(?!)" for r in rules)
    assert adapter.last_scan
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_calendar_adapter_generation_opt_in_and_no_duplicate_queue(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [
        {"summary": "Jazz Class"},
        {"summary": "Jazz Class"},
        {"summary": "Swimming Lessons"},
        {"summary": "School"},
    ]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events, enabled=True)
    await adapter.async_refresh()
    assert queue.status()["pending"] == ["Jazz Class", "Swimming Lessons", "School"]
    await adapter.async_refresh()
    assert queue.status()["pending"] == ["Jazz Class", "Swimming Lessons", "School"]
    assert queue.status()["next_run_at"] is None
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_calendar_adapter_image_saved_refreshes_map_without_polling(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "Doctor (Hanna) + Checkup?"}]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events)
    calls = 0
    original_call = ha.services.async_call

    async def track_call(*args, **kwargs):
        nonlocal calls
        if args[:2] == ("calendar", "get_events"):
            calls += 1
        return await original_call(*args, **kwargs)

    monkeypatch.setattr(ha.services, "async_call", track_call)
    await adapter.async_refresh()
    assert calls == 1
    assert adapter.images == {}
    captured = []
    adapter.add_listener(lambda: captured.append(dict(adapter.images)))
    img = ha.base / "www/activity_images/new.png"
    img.parent.mkdir(parents=True)
    Image.new("RGBA", (60, 40)).save(img)
    url = "/local/activity_images/new.png?v=23"
    await configured[0].async_remember("Doctor (Hanna) + Checkup?", url)
    adapter.image_saved("Doctor (Hanna) + Checkup?", url)
    await asyncio.wait_for(adapter._reconcile_task, 3)
    assert calls == 1  # Refreshing the library never re-queries calendar provider.
    assert adapter.images == {"Doctor (Hanna) + Checkup?": url}
    image_rule = [r for r in adapter.rules if r.get("label_type") == "image"][0]
    assert image_rule["allowlist"] == r"^Doctor \(Hanna\) \+ Checkup\?$"
    assert image_rule["label"] == url
    assert captured[-1] == adapter.images
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_calendar_refresh_failure_preserves_last_known_icons(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "First icon"}]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events)
    await adapter.async_refresh()
    old_titles = dict(adapter.calendar_titles)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("Temporary calendar failure")

    monkeypatch.setattr(ha.services, "async_call", unavailable)
    result = await adapter.async_refresh()
    assert result["error"] == "RuntimeError: Temporary calendar failure"
    assert adapter.calendar_titles == old_titles
    assert adapter.rules[0]["entity"] == "calendar.school"
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_calendar_title_limit_and_shutdown_unsubscribe(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [
        {"summary": f"Event {i}"} for i in range(150)
    ]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events, enabled=True)
    await adapter.async_refresh()
    assert len(adapter.calendar_titles["calendar.school"]) == 64
    assert queue.status()["pending"] == []
    assert adapter.status()["complete"] is False
    assert not ha.services.calls
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_calendar_start_tracks_state_and_periodic_scan(ha, configured, monkeypatch):
    events = {"calendar.school": {"events": [{"summary": "An event"}]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events)
    import custom_components.activity_images.calendar_adapter as adapter_module

    tracked = []
    unsubscribed = []
    callbacks = []

    def fake_track_state(hass, ids, callback):
        tracked.append(("state", tuple(ids)))
        callbacks.append(callback)
        return lambda: unsubscribed.append("state")

    def fake_track_time(hass, callback, interval):
        tracked.append(("time", interval.total_seconds()))
        callbacks.append(callback)
        return lambda: unsubscribed.append("time")

    monkeypatch.setattr(adapter_module, "async_track_state_change_event", fake_track_state)
    monkeypatch.setattr(adapter_module, "async_track_time_interval", fake_track_time)
    await adapter.async_start()
    await adapter.async_refresh()
    assert ("state", ("calendar.school",)) in tracked
    assert ("time", 15 * 60) in tracked
    assert adapter.calendar_titles["calendar.school"] == ["An event"]
    callbacks[0](None)
    await asyncio.wait_for(adapter._scan_task, 3)
    await adapter.async_shutdown()
    assert set(unsubscribed) == {"state", "time"}


@pytest.mark.asyncio
async def test_calendar_service_response_must_be_mapping(ha, configured, monkeypatch):
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, [])
    result = await adapter.async_refresh()
    assert "did not return a calendar mapping" in result["error"]
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_real_engine_callback_updates_adapter_after_generation(ha, configured, monkeypatch):
    cache, engine = configured
    events = {"calendar.school": {"events": [{"summary": "New activity"}]}}
    adapter, queue, _ = _calendar_test_setup(ha, configured, monkeypatch, events)
    await adapter.async_refresh()
    engine.image_saved_callback = adapter.image_saved
    result = await engine.async_generate("New activity")
    assert result["reused"] is False
    await asyncio.wait_for(adapter._reconcile_task, 3)
    assert adapter.images["New activity"] == result["image_url"]
    assert len(ha.services.calls) == 1
    engine.image_saved_callback = None
    await adapter.async_shutdown()


@pytest.mark.asyncio
async def test_integration_calendar_service_and_platform_lifecycle(ha, monkeypatch):
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    entry.options = {
        const_module.CONF_CALENDARS: ["calendar.school"],
        const_module.CONF_AUTO_GENERATE: False,
        const_module.CONF_LOOKAHEAD_DAYS: 30,
    }
    async def get_events(call):
        return {"calendar.school": {"events": [{"summary": "New event"}]}}

    ha.services.async_register("calendar", "get_events", get_events)
    assert await integration.async_setup_entry(ha, entry)
    assert ("load", ("sensor", "ai_task")) in ha.forwarded
    await entry.runtime_data.calendar.async_refresh()
    assert entry.runtime_data.calendar.calendar_titles["calendar.school"] == ["New event"]
    assert len(ha.services.registered) == 9  # Eight activity actions + calendar service.
    result = await ha.services.async_call("activity_images", "refresh_calendars", {})
    assert result["tracked_titles"] == 1
    assert await integration.async_unload_entry(ha, entry)
    assert ("unload", ("sensor", "ai_task")) in ha.forwarded
    assert entry.runtime_data is None

@pytest.mark.asyncio
async def test_existing_png_can_be_linked_without_provider(ha, monkeypatch):
    from unittest.mock import patch

    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    entry.data = {}
    entry.options = {
        const_module.CONF_CALENDARS: ["calendar.school"],
        const_module.CONF_AUTO_GENERATE: False,
    }

    async def get_events(call):
        return {"calendar.school": {"events": [{"summary": "Green Waste Collection"}]}}

    ha.services.async_register("calendar", "get_events", get_events)
    await integration.async_setup_entry(ha, entry)
    await entry.runtime_data.calendar.async_refresh()
    assert not entry.runtime_data.generator.settings.get(const_module.CONF_AI_ENTITY)
    assert entry.runtime_data.calendar.images == {}

    file = ha.base / "www" / "activity_images" / "existing.png"
    file.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (32, 32), (25, 20, 10, 255)).save(file)
    response = await ha.services.async_call(
        "activity_images", "link_existing_image",
        {"title": "Green Waste Collection", "image_url": "/local/activity_images/existing.png"},
    )
    assert response["linked"] is True
    assert entry.runtime_data.calendar.images == {
        "Green Waste Collection": "/local/activity_images/existing.png"
    }
    cache, calendar = entry.runtime_data.cache, entry.runtime_data.calendar
    url = response["image_url"]
    link = {"title": "Library alias", "image_url": url}
    old_images = dict(calendar.images)
    conflict = integration.MappingConflict("Image mapping changed during lookup; retry lookup")
    concurrent_link = {**link, "title": "Concurrent alias"}
    with patch.object(cache, "async_find", side_effect=conflict) as lookup:
        result = await ha.services.async_call("activity_images", "link_existing_image", concurrent_link)
        lookup.assert_awaited_once_with("Green Waste Collection", touch=False, prune=False)
        assert result == {**concurrent_link, "linked": True}
        assert ha.saved[cache._store.key]["entries"]["concurrent alias"]["image_url"] == url
        assert calendar.images == old_images
        assert calendar.display_error and calendar.status()["error"] == calendar.display_error
        with pytest.raises(integration.MappingConflict):
            await calendar.async_reconcile()
    await calendar.async_reconcile(display_only=True)
    assert calendar.display_error is None

    notifications = []
    calendar.add_listener(lambda: notifications.append(calendar.status()["error"]))

    async def unwritten(_snapshot):
        return None

    with monkeypatch.context() as fault:
        fault.setattr(cache._store, "async_save", unwritten)
        with pytest.raises(MockHomeAssistantError) as failure:
            await ha.services.async_call("activity_images", "link_existing_image", link)
        assert failure.value.translation_key == "local_storage_failed"
        assert cache.exact("Library alias") is None

    inspection_calls = []

    def unavailable(root):
        inspection_calls.append(root)
        raise PermissionError("Temporary image inspection failure")

    with monkeypatch.context() as fault:
        fault.setitem(type(cache)._async_url_exists.__globals__, "open_root", unavailable)
        result = await ha.services.async_call("activity_images", "link_existing_image", link)
        assert inspection_calls
        assert result == {**link, "linked": True}
        assert ha.saved[cache_module.STORAGE_KEY]["entries"]["library alias"]["image_url"] == url
        assert calendar.images == old_images
        warning = calendar.display_error
        assert warning and notifications == [warning]
        assert calendar.status()["complete"]
        with pytest.raises(PermissionError, match="Temporary image inspection failure"):
            await calendar.async_reconcile()

    await calendar.async_reconcile(display_only=True)
    assert calendar.images == old_images
    assert notifications == [warning, None]
    assert len(ha.services.calls) == 0
    assert file.exists()
    with pytest.raises(sys.modules["homeassistant.exceptions"].HomeAssistantError):
        await ha.services.async_call(
            "activity_images", "link_existing_image",
            {"title": "Bad path", "image_url": "/local/activity_images/../../secret.png"},
        )
    with pytest.raises(sys.modules["homeassistant.exceptions"].HomeAssistantError):
        await ha.services.async_call(
            "activity_images", "link_existing_image",
            {"title": "Missing", "image_url": "/local/activity_images/no-such-file.png"},
        )
    assert file.exists()
    await integration.async_unload_entry(ha, entry)


# Stage 5: AI Task wrapper unit tests (official output contract, fake provider).
def _load_ai_wrapper():
    _load_integration_entrypoint()
    import dataclasses
    import importlib.util
    import types

    _load_integration_entrypoint()
    if "homeassistant.helpers.device_registry" not in sys.modules:
        dr = _package("homeassistant.helpers.device_registry")
        dr.DeviceEntryType = SimpleNamespace(SERVICE="service")
        dr.DeviceInfo = SimpleNamespace
    if "homeassistant.helpers.entity_platform" not in sys.modules:
        _package("homeassistant.helpers.entity_platform")
    sys.modules["homeassistant.helpers.entity_platform"].AddConfigEntryEntitiesCallback = object

    fake_ai = types.ModuleType("homeassistant.components.ai_task")

    class AITaskEntity:
        _attr_entity_id = None

        @property
        def entity_id(self):
            return self._attr_entity_id

    @dataclasses.dataclass
    class GenImageTask:
        name: str
        instructions: str
        attachments: list | None = None

    @dataclasses.dataclass
    class GenImageTaskResult:
        image_data: bytes
        conversation_id: str
        mime_type: str
        width: int
        height: int
        revised_prompt: str | None = None

    fake_ai.AITaskEntity = AITaskEntity
    fake_ai.AITaskEntityFeature = SimpleNamespace(GENERATE_IMAGE=4)
    ai_const = sys.modules.setdefault("homeassistant.components.ai_task.const", types.ModuleType("homeassistant.components.ai_task.const"))
    ai_const.__dict__.setdefault("AITaskEntityFeature", SimpleNamespace(GENERATE_IMAGE=4, SUPPORT_ATTACHMENTS=2))
    fake_ai.GenImageTask = GenImageTask
    fake_ai.GenImageTaskResult = GenImageTaskResult
    sys.modules["homeassistant.components.ai_task"] = fake_ai
    sys.modules["homeassistant.components"].ai_task = fake_ai

    spec = importlib.util.spec_from_file_location(
        "custom_components.activity_images._ai_wrapper_test",
        ROOT / "ai_task.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, fake_ai


def test_upstream_home_tasks_protocol_keeps_readable_title_only():
    wrapper, ai = _load_ai_wrapper()
    extract = wrapper.extract_home_tasks_title
    raw = "Green Waste Collection\n\nThe image must have a square 1:1 aspect ratio."
    assert extract("home_tasks_a98f", raw) == "Green Waste Collection"
    assert extract("home_tasks_a98f", "Kids' Swimming\n\nThe image must have a square 1:1 aspect ratio.") == "Kids' Swimming"
    for task_name, instructions in (
        ("activity_image_123", raw),
        ("home_tasks_123", "An event without a standard suffix"),
        ("home_tasks_123", "\n\nThe image must have a square 1:1 aspect ratio."),
        ("home_tasks_123", "One\nTwo\n\nThe image must have a square 1:1 aspect ratio."),
        ("home_tasks_123", "T" * 256 + "\n\nThe image must have a square 1:1 aspect ratio."),
    ):
        with pytest.raises(wrapper.HomeAssistantError):
            extract(task_name, instructions)


@pytest.mark.asyncio
async def test_wrapper_returns_processed_png_and_reuses_original_cache(ha):
    import io

    wrapper_module, ai = _load_ai_wrapper()
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)

    entity = wrapper_module.ActivityImagesAITaskEntity(entry)
    entity.hass = ha
    entity._attr_entity_id = "ai_task.activity_images"
    ha._states["ai_task.mock"] = SimpleNamespace(state="idle", attributes={"supported_features": 4})
    ha.services.has_service = lambda domain, service: (domain, service) == ("ai_task", "generate_image") or (domain, service) in ha.services.registered
    assert entity.available
    assert entity._attr_supported_features == 4
    assert entity._attr_unique_id == f"{entry.entry_id}_ai_task"

    task = ai.GenImageTask(
        name="home_tasks_38d5f3ce",
        instructions="Green Waste Collection\n\nThe image must have a square 1:1 aspect ratio.",
    )
    chat = SimpleNamespace(conversation_id="test-conversation-123")
    first = await entity._async_generate_image(task, chat)
    assert first.mime_type == "image/png"
    assert first.conversation_id == chat.conversation_id
    assert first.height == 512
    assert 0 < first.width <= 1024
    assert first.image_data[:8] == b"\x89PNG\r\n\x1a\n"
    assert "tactile" in first.revised_prompt.lower()
    assert "Green Waste Collection" in first.revised_prompt
    assert "The image must have a square 1:1 aspect ratio." not in first.revised_prompt
    with Image.open(io.BytesIO(first.image_data)) as image:
        assert image.format == "PNG"
        assert image.size == (first.width, first.height)

    assert len(ha.services.calls) == 1
    request = ha.services.calls[0][2]
    assert request["entity_id"] == "ai_task.mock"
    assert request["instructions"] == first.revised_prompt
    second = await entity._async_generate_image(task, chat)
    assert second.image_data == first.image_data
    assert len(ha.services.calls) == 1
    assert await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_wrapper_unavailable_without_provider_and_recursion_guard(ha):
    wrapper_module, ai = _load_ai_wrapper()
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    entry.data[const_module.CONF_AI_ENTITY] = ""
    await integration.async_setup_entry(ha, entry)
    entity = wrapper_module.ActivityImagesAITaskEntity(entry)
    entity.hass = ha
    entity._attr_entity_id = "ai_task.activity_images"
    task = ai.GenImageTask(
        name="home_tasks_a",
        instructions="Swimming\n\nThe image must have a square 1:1 aspect ratio.",
    )
    chat = SimpleNamespace(conversation_id="test")
    assert not entity.available
    with pytest.raises(wrapper_module.HomeAssistantError, match="real AI Task"):
        await entity._async_generate_image(task, chat)
    entry.options[const_module.CONF_AI_ENTITY] = "ai_task.activity_images"
    entry.options[const_module.CONF_AI_ENTITY] = "ai_task.activity_images"
    assert not entity.available
    with pytest.raises(wrapper_module.HomeAssistantError, match="cannot use itself"):
        await entity._async_generate_image(task, chat)
    assert len(ha.services.calls) == 0
    await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_wrapper_rejects_extra_attachments(ha):
    wrapper_module, ai = _load_ai_wrapper()
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    entity = wrapper_module.ActivityImagesAITaskEntity(entry)
    entity.hass = ha
    entity._attr_entity_id = "ai_task.activity_images"
    task = ai.GenImageTask(
        name="home_tasks_ef",
        instructions="School\n\nThe image must have a square 1:1 aspect ratio.",
        attachments=[SimpleNamespace(path=ha.base / "rejected-attachment.jpg")],
    )
    with pytest.raises(wrapper_module.HomeAssistantError, match="does not accept"):
        await entity._async_generate_image(task, SimpleNamespace(conversation_id="test"))
    assert len(ha.services.calls) == 0
    await integration.async_unload_entry(ha, entry)



@pytest.mark.asyncio
async def test_ai_wrapper_rejects_nonlocal_or_malformed_png_paths(ha, monkeypatch):
    wrapper_module, ai = _load_ai_wrapper()
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    entity = wrapper_module.ActivityImagesAITaskEntity(entry)
    entity.hass = ha
    entity._attr_entity_id = "ai_task.activity_images"
    task = ai.GenImageTask(
        name="home_tasks_a1",
        instructions="Event\n\nThe image must have a square 1:1 aspect ratio.",
    )
    async def bad_result(url):
        return {"image_url": url}

    for url in (
        "https://somewhere.example/unsafe.png",
        "/local/activity_images/../../secrets.png",
        "/local/activity_images/%2e%2e%2fsecrets.png",
        "/local/activity_images/%5chidden.png",
        "/local/activity_images/.hidden.png",
        "/local/activity_images/not-a-png.jpg",
        "file:///etc/passwd",
        "/local/activity_images/test.png#fragment",
    ):
        async def fake_generate(_title, *, force=False, result=url):
            return await bad_result(result)
        monkeypatch.setattr(entry.runtime_data.generator, "async_generate", fake_generate)
        with pytest.raises(wrapper_module.HomeAssistantError, match="invalid image URL|nonlocal image URL|Invalid image filename|Unable to read processed"):
            await entity._async_generate_image(
                task, SimpleNamespace(conversation_id="reject")
            )
    assert len(ha.services.calls) == 0
    await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_ai_task_platform_exports_exactly_one_stable_entity(ha):
    wrapper_module, ai = _load_ai_wrapper()
    entry = MockConfigEntry()
    found = []
    await wrapper_module.async_setup_entry(
        ha, entry, lambda entities: found.extend(entities)
    )
    assert len(found) == 1
    assert found[0]._attr_unique_id == f"{entry.entry_id}_ai_task"
    assert found[0]._attr_name is None
    assert found[0]._attr_device_info.name == "Activity Images"
    assert found[0]._attr_translation_key == "generator"
    assert found[0]._attr_supported_features == ai.AITaskEntityFeature.GENERATE_IMAGE

@pytest.mark.asyncio
async def test_custom_prompt_reaches_provider_with_literal_title(ha, configured):
    """Only rendered instructions change; provider and image pipeline are shared."""
    _cache, generator = configured
    generator.settings[const_module.CONF_PROMPT_TEMPLATE] = "Icon of {title}"
    await generator.async_generate("Craft {party}", force=True)
    assert ha.services.calls[-1][2]["instructions"] == "Icon of Craft {party}"


@pytest.mark.asyncio
async def test_native_action_error_boundary_preserves_retry_barriers(ha):
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    try:
        error = sys.modules["homeassistant.exceptions"].HomeAssistantError
        validation = sys.modules["homeassistant.exceptions"].ServiceValidationError
        ha.services.fail = True
        with pytest.raises(error, match="review Queue & history"):
            await ha.services.async_call("activity_images", "generate_image", {"title": "Failed provider"})
        assert len(ha.services.calls) == 1
        with pytest.raises(validation, match="explicit retry"):
            await ha.services.async_call("activity_images", "generate_image", {"title": "Failed provider"})
        assert len(ha.services.calls) == 1
        with pytest.raises(validation, match="Specify a title"):
            await ha.services.async_call("activity_images", "forget_image", {})
        ha.services.fail = False
        entry.options[const_module.CONF_AI_ENTITY] = ""
        with pytest.raises(validation, match="Configure an ai_task"):
            await ha.services.async_call("activity_images", "generate_image", {"title": "No provider"})
        assert len(ha.services.calls) == 1
    finally:
        await integration.async_unload_entry(ha, entry)


@pytest.mark.asyncio
async def test_public_action_persistence_and_calendar_failures_are_native_errors(ha, monkeypatch):
    integration = _load_integration_entrypoint()
    await integration.async_setup(ha, {})
    entry = MockConfigEntry()
    await integration.async_setup_entry(ha, entry)
    try:
        runtime = entry.runtime_data
        error = sys.modules["homeassistant.exceptions"].HomeAssistantError
        validation = sys.modules["homeassistant.exceptions"].ServiceValidationError

        async def disk_failure(*_args, **_kwargs):
            raise OSError("Synthetic local write failure")

        monkeypatch.setattr(runtime.queue, "async_clear_errors", disk_failure)
        with pytest.raises(error, match="persist local data"):
            await ha.services.async_call("activity_images", "clear_errors", {})

        async def invalid_values(*_args, **_kwargs):
            raise ValueError("Invalid requested values")

        monkeypatch.setattr(runtime.queue, "async_cancel", invalid_values)
        with pytest.raises(validation, match="rejected"):
            await ha.services.async_call("activity_images", "cancel_queued", {"titles": ["Test"]})

        async def unavailable():
            return {"error": "Simulated calendar outage"}

        monkeypatch.setattr(runtime.calendar, "async_refresh", unavailable)
        with pytest.raises(error, match="Calendar refresh failed"):
            await ha.services.async_call("activity_images", "refresh_calendars", {})
        assert not ha.services.calls
    finally:
        await integration.async_unload_entry(ha, entry)
