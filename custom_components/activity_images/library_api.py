"""Admin-only library transport and reload-safe Home Assistant registrations."""
from __future__ import annotations

from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.components.websocket_api import ActiveConnection
from urllib.parse import unquote

import probatio as p
from aiohttp import web
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import (
    KEY_HASS,
    HomeAssistantView,
    StaticPathConfig,
    require_admin,
)
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .image_cache import MappingConflict
from .library import IMAGE_API, validate_title
from .settings import get_runtime as _runtime

PANEL_ROUTE = "activity-images"
MODULE_URL = "/activity_images/activity-images-panel.js"
_REGISTRATION = f"{DOMAIN}_library_registration"
_TITLE = p.All(str, p.Length(min=1, max=255))
_ID = p.All(str, p.Length(min=1, max=128))
_SCHEMAS: dict[str, dict[Any, Any]] = {
    "list": {
        p.Optional("query", default=""): p.All(str, p.Length(max=255)),
        p.Optional("exact_title"): _TITLE,
        p.Optional("filter", default="all"): p.In(["all", "linked", "unlinked", "generated"]),
        p.Optional("offset", default=0): p.All(int, p.Range(min=0)),
        p.Optional("limit", default=48): p.All(int, p.Range(min=1, max=96)),
        p.Optional("refresh", default=False): bool,
    },
    "get": {p.Required("image_id"): _ID},
    "link": {p.Required("image_id"): _ID, p.Required("title"): _TITLE, p.Optional("replace", default=False): bool},
    "unlink": {p.Required("image_id"): _ID, p.Required("title"): _TITLE},
    "generate": {p.Required("title"): _TITLE, p.Optional("image_id"): _ID},
    "jobs": {},
    "accept": {p.Required("job_id"): _ID},
    "discard": {p.Required("job_id"): _ID},
    "cancel": {p.Required("titles"): p.All([_TITLE], p.Length(min=1, max=64))},
    "retry": {p.Optional("job_id"): _ID, p.Optional("title"): _TITLE},
    "clear_errors": {},
    "restore_auto": {p.Required("title"): _TITLE, p.Required("revision"): p.All(str, p.Match(r"^[a-f0-9]{32}$")), p.Required("confirm"): True},
    "delete_plan": {p.Required("image_ids"): p.All([_ID], p.Length(min=1, max=64))},
    "delete": {p.Required("token"): _ID, p.Required("regenerate"): bool, p.Required("confirm"): True},
    "deletions": {},
    "delete_retry_plan": {p.Required("operation_id"): _ID},
    "delete_retry": {p.Required("operation_id"): _ID, p.Required("token"): _ID, p.Required("confirm"): True},
    "delete_abandon": {p.Required("operation_id"): _ID, p.Required("confirm"): True},
}


async def _dispatch(hass: HomeAssistant, command: str, args: dict[str, Any]) -> object:
    runtime = _runtime(hass)
    library, queue = runtime.library, runtime.queue
    if command == "list":
        return await library.async_list(**args)
    if command == "get":
        return await library.async_get(args["image_id"])
    if command in {"link", "unlink"}:
        title = validate_title(args["title"])
        url = await library.async_url(args["image_id"])
        if command == "link":
            await runtime.cache.async_link(title, url, replace=args["replace"])
        else:
            await runtime.cache.async_unlink(title, url)
        await runtime.calendar.async_reconcile(display_only=True)
        return {"title": title, "image_url": url, "linked": command == "link"}
    if command == "generate":
        return await library.async_generate(queue, **args)
    if command == "jobs":
        jobs_response = queue.status()
        await library.async_inventory()
        for job in jobs_response["jobs"]:
            candidate_url = queue.candidate_url(job["id"])
            image_id = library.image_id(unquote(candidate_url.split("?", 1)[0].rsplit("/", 1)[-1])) if candidate_url else None
            image = library._images.get(image_id) if image_id else None
            if image is None or runtime.cache.is_deleted(candidate_url or ""):
                job.update({"image_id": None, "image_url": None, "thumbnail_url": None, "result_unavailable": bool(candidate_url)})
            else:
                job.update({"image_id": image_id, "image_url": f"{IMAGE_API}/{image_id}/master",
                            "thumbnail_url": f"{IMAGE_API}/{image_id}/thumbnail" if "thumbnail" in image["files"] else f"{IMAGE_API}/{image_id}/preview"})
        return {**jobs_response, "operations": runtime.deletions.operations() if runtime.deletions else []}
    if command in {"delete_plan", "delete", "deletions", "delete_retry_plan", "delete_retry", "delete_abandon"}:
        deletions = runtime.deletions
        if deletions is None:
            raise HomeAssistantError("Activity Images deletion manager is unavailable", translation_domain=DOMAIN, translation_key="deletion_unavailable")
        if command == "deletions":
            return {"operations": deletions.operations()}
        if command == "delete_plan":
            return await deletions.async_plan(**args)
        if command == "delete":
            return await deletions.async_delete(**args)
        if command == "delete_retry_plan":
            return await deletions.async_retry_plan(**args)
        if command == "delete_abandon":
            return await deletions.async_abandon(**args)
        return await deletions.async_retry(**args)
    if command == "accept":
        result = queue.candidate_url(args["job_id"])
        if result:
            await library.async_url(library.image_id(result.split("?", 1)[0].rsplit("/", 1)[-1]))
        response = await queue.async_accept(args["job_id"])
        library.invalidate()
        await runtime.calendar.async_reconcile(display_only=True)
        return response
    if command == "discard":
        return await queue.async_discard(args["job_id"])
    if command == "cancel":
        return {"cancelled": await queue.async_cancel(args["titles"])}
    if command == "retry":
        if ("job_id" in args) == ("title" in args):
            raise ValueError("Specify exactly one of job_id or title")
        return await queue.async_retry(**args)
    if command == "clear_errors":
        return {"cleared": await queue.async_clear_errors(preserve_retry_blocks=True)}
    if command == "restore_auto":
        return await queue.async_restore_auto(args["title"], args["revision"], args["confirm"])
    raise ValueError("Unknown command")


def _handler(command: str, fields: Mapping[Any, Any]) -> Callable[..., None]:
    @websocket_api.websocket_command({"type": f"{DOMAIN}/library/{command}", **fields})
    @websocket_api.require_admin
    @websocket_api.async_response
    async def handle(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        try:
            result = await _dispatch(hass, command, {k: v for k, v in msg.items() if k not in {"id", "type"}})
        except MappingConflict as exc:
            connection.send_error(msg["id"], "conflict", str(exc))
        except (ValueError, OSError, HomeAssistantError) as exc:
            connection.send_error(msg["id"], "library_error", str(exc))
        else:
            connection.send_result(msg["id"], result)
    return handle


class LibraryImageView(HomeAssistantView):
    url = IMAGE_API + "/{image_id}/{asset}"
    name = "api:activity_images:library"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request, image_id: str, asset: str) -> web.Response:
        try:
            runtime = _runtime(request.app[KEY_HASS])
            data, content_type = await runtime.library.async_read(image_id, asset)
        except HomeAssistantError as exc:
            raise web.HTTPServiceUnavailable(text=str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise web.HTTPNotFound() from exc
        return web.Response(body=data, content_type=content_type, headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })


async def async_register_manager(hass: HomeAssistant) -> None:
    """Durable routes resolve the current runtime; the panel is entry-owned."""
    registered = hass.data.setdefault(_REGISTRATION, set())
    if "static" not in registered:
        await hass.http.async_register_static_paths([
            StaticPathConfig(
                MODULE_URL, str(Path(__file__).parent / "frontend" / "activity-images-panel.js"), False,
            ),
            StaticPathConfig(
                "/activity_images/settings",
                str(Path(__file__).parent / "frontend" / "settings"),
                False,
            ),
            StaticPathConfig(
                "/activity_images/coverage",
                str(Path(__file__).parent / "frontend" / "coverage"),
                False,
            ),
        ])
        registered.add("static")
    if "http" not in registered:
        hass.http.register_view(LibraryImageView())
        from .settings_media import ReferencePreviewView
        hass.http.register_view(ReferencePreviewView())
        registered.add("http")
    if "ws" not in registered:
        for command, fields in _SCHEMAS.items():
            websocket_api.async_register_command(hass, _handler(command, fields))
        from .settings_api import async_register_settings
        async_register_settings(hass)
        from .calendar_api import async_register_calendar_api
        async_register_calendar_api(hass)
        registered.add("ws")
    await panel_custom.async_register_panel(
        hass, frontend_url_path=PANEL_ROUTE, webcomponent_name="activity-images-panel",
        sidebar_title="Activity Images", sidebar_icon="mdi:image-multiple",
        module_url=MODULE_URL, require_admin=True,
    )


def async_remove_manager(hass: HomeAssistant) -> None:
    frontend.async_remove_panel(hass, PANEL_ROUTE, warn_if_unknown=False)
