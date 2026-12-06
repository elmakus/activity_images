"""Real Home Assistant Core 2026.12.0 / Python 3.14.10 action-registry smoke test.

No connected Home Assistant modified; no real AI provider calls.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from homeassistant.config_entries import ConfigEntries  # noqa: E402
from homeassistant.core import CoreState, HomeAssistant, SupportsResponse  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.util.file import WriteError, write_utf8_file_atomic  # noqa: E402

from custom_components.activity_images import (  # noqa: E402
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.activity_images.sensor import async_setup_entry as setup_sensor  # noqa: E402


class TestEntry:
    entry_id = "isolated_smoke_entry"
    data = {"ai_task_entity_id": "ai_task.mock"}
    options = {}
    runtime_data: Any = None

    def add_update_listener(self, callback):
        return lambda: None

    def async_on_unload(self, callback):
        self.callback = callback


async def run():
    with tempfile.TemporaryDirectory(prefix="ha-activity-images-smoke-") as tempdir:
        hass: Any = HomeAssistant(tempdir)
        hass.state = CoreState.running
        hass.states.async_set("calendar.demo", "off")
        from smoke_library_ha import prepare_http
        await prepare_http(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        await er.async_load(hass)

        assert await async_setup(hass, {})
        assert hass.services.has_service("activity_images", "generate_image")
        assert hass.services.has_service("activity_images", "queue_status")
        try:
            await hass.services.async_call(
                "activity_images", "queue_status", {}, blocking=True, return_response=True,
            )
        except HomeAssistantError as exc:
            assert "not configured" in str(exc)
        else:
            raise AssertionError("Service should reject missing config")

        source = Path(tempdir) / "fake-provider-result.png"
        picture = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        picture.putpixel((40, 40), (200, 30, 60, 255))
        picture.save(source)
        provider_calls = []

        async def mock_provider(call) -> dict[str, Any]:
            provider_calls.append(call.data)
            return {"media_source_id": "media-source://ai_task/image/test.png"}

        hass.services.async_register(
            "ai_task", "generate_image", mock_provider,
            supports_response=SupportsResponse.ONLY,
        )

        async def mock_resolve(hass, media, user):
            assert media == "media-source://ai_task/image/test.png"
            return SimpleNamespace(path=source, url="/api/ai_task/image/test.png")

        async def mock_get_events(call) -> dict[str, Any]:
            assert call.data["entity_id"] == ["calendar.demo"]
            return {"calendar.demo": {"events": [
                {"summary": "Green Waste Collection", "start": "2026-11-03T09:00:00"}
            ]}}

        hass.services.async_register(
            "calendar", "get_events", mock_get_events,
            supports_response=SupportsResponse.ONLY,
        )
        entry: Any = TestEntry()
        entry.data = {
            "ai_task_entity_id": "ai_task.mock",
            "calendar_entity_ids": ["calendar.demo"],
            "calendar_lookahead_days": 30,
            "generate_missing_calendar_images": False,
        }
        async def fake_forward(*_args, **_kwargs):
            return None

        async def fake_unload(*_args, **_kwargs):
            return True

        hass.config_entries = SimpleNamespace(
            async_entries=lambda *_: [entry],
            async_forward_entry_setups=fake_forward,
            async_unload_platforms=fake_unload,
            async_update_entry=lambda item, *, options: setattr(item, "options", options),
        )
        with patch(
            "custom_components.activity_images.generated_image.async_resolve_media",
            side_effect=mock_resolve,
        ):
            assert await async_setup_entry(hass, entry)
            first = await hass.services.async_call(
                "activity_images", "generate_image",
                {"title": "Green Waste Collection"},
                blocking=True, return_response=True,
            )
            assert first["reused"] is False
            assert entry.runtime_data.calendar.calendars == ("calendar.demo",)
            await asyncio.sleep(0.02)
            entities = []
            await setup_sensor(hass, entry, entities.extend)
            assert len(entities) == 1
            sensor = entities[0]
            assert sensor.unique_id == entry.entry_id + "_library"
            with patch.object(sensor, "async_write_ha_state") as write:
                await sensor.async_added_to_hass()
                entry.runtime_data.calendar._notify()
                write.assert_called_once()
                await sensor.async_will_remove_from_hass()
                entry.runtime_data.calendar._notify()
                write.assert_called_once()
                await sensor.async_will_remove_from_hass()
            assert sensor.native_value == 1
            assert sensor.extra_state_attributes["images"]["Green Waste Collection"] == first["image_url"]
            assert sensor.extra_state_attributes["calendar_rules"][0]["label_type"] == "image"
            second = await hass.services.async_call(
                "activity_images", "generate_image",
                {"title": "Green Waste Collection"},
                blocking=True, return_response=True,
            )
            assert second["reused"] is True
            cache = entry.runtime_data.cache
            missing_title = "Green Waste Collections"
            missing_url = "/local/activity_images/absent.png"
            await cache.async_remember(missing_title, missing_url)
            before = cache.entries()
            store_path = Path(cache._store.path)
            saved = await hass.async_add_executor_job(store_path.read_bytes)
            assert await cache.async_find(missing_title, similar=False, touch=False, prune=False) is None
            assert cache.exact(missing_title) == missing_url

            def fail_cache_write(filename, *args, **kwargs):
                if filename == cache._store.path:
                    raise WriteError("Synthetic cache write failure")
                return write_utf8_file_atomic(filename, *args, **kwargs)

            for query, target, fault in (
                ("Green Waste Collection", "custom_components.activity_images.image_cache.open_root",
                 PermissionError("Temporary inspection failure")),
                (missing_title, "homeassistant.helpers.storage.write_utf8_file_atomic", fail_cache_write),
            ):
                with patch(target, side_effect=fault):
                    try:
                        await hass.services.async_call(
                            "activity_images", "resolve_images", {"titles": [query], "enqueue_missing": True},
                            blocking=True, return_response=True,
                        )
                    except HomeAssistantError as exc:
                        assert exc.translation_key == "local_storage_failed"
                        assert isinstance(exc.__cause__, OSError)
                    else:
                        raise AssertionError(f"Resolution hid a local storage failure for {query}")
                assert cache.entries() == before
                assert await hass.async_add_executor_job(store_path.read_bytes) == saved

            assert await cache.async_find(missing_title, similar=False) is None
            assert cache.exact(missing_title) is None
            envelope = json.loads(await hass.async_add_executor_job(store_path.read_bytes))
            assert envelope["data"]["entries"] == cache.entries()
            found = await hass.services.async_call(
                "activity_images", "resolve_images",
                {"titles": ["Green Waste Collection"], "enqueue_missing": False},
                blocking=True, return_response=True,
            )
            assert found["images"]["Green Waste Collection"] == first["image_url"]
            assert found["image_metadata"]["Green Waste Collection"]["height"] == 512
            assert len(provider_calls) == 1
            from custom_components.activity_images.diagnostics import async_get_config_entry_diagnostics
            diagnostics = await async_get_config_entry_diagnostics(hass, entry)
            assert diagnostics["runtime_loaded"] and diagnostics["mappings"] == 1
            assert diagnostics["queue_states"] == {"completed": 1}
            assert diagnostics["deletion_states"] == {}
            assert "entity_id" not in diagnostics["provider"]
            assert await async_unload_entry(hass, entry)
            try:
                await hass.services.async_call(
                    "activity_images", "queue_status", {},
                    blocking=True, return_response=True,
                )
            except HomeAssistantError as exc:
                assert "not configured" in str(exc)
            else:
                raise AssertionError("Service should reject calls after unload")

        from homeassistant.const import __version__
        print(f"ACTUAL_HA_CALENDAR_SMOKE_PASS ha={__version__} python={sys.version.split()[0]}",
              len(provider_calls), first["image_url"])

asyncio.run(run())
