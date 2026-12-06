"""Bounded retries for explicit rate-limit rejection, never unknown outcomes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import sys
from typing import Awaitable, Callable, Iterator, TypeVar

from aiohttp import ClientConnectionError, ClientResponseError
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T")
MAX_ATTEMPTS = 3  # Includes the first request: only two retries.
MAX_DELAY_SECONDS = 120.0


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """Walk wrapped provider errors (HA may wrap aiohttp/OpenAI exceptions)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(6):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        yield current
        cause = current.__cause__
        if (
            cause is None
            and current.__suppress_context__
            and type(current) is HomeAssistantError
            and current.translation_domain == "ai_task_cli_proxy"
            and current.translation_key == "generation_http_status"
            and current.translation_placeholders == {"status": "429"}
            and isinstance(current.__context__, ClientResponseError)
            and current.__context__.status == 429
        ):
            # CLIProxyAPI 0.5.0 raises its generation HTTP error from None.
            cause = current.__context__
        current = cause


def _statuses(exc: BaseException) -> Iterator[int]:
    for candidate in (exc, getattr(exc, "response", None)):
        if candidate is None:
            continue
        for field in ("status", "status_code"):
            value = getattr(candidate, field, None)
            if isinstance(value, int) and not isinstance(value, bool):
                yield value


def _transient(exc: BaseException) -> bool:
    # A Cloud exception implies the optional SDK is already loaded.
    cloud_llm = sys.modules.get("hass_nabucasa.llm")
    for item in _chain(exc):
        if isinstance(item, (TimeoutError, ConnectionError, ClientConnectionError, asyncio.CancelledError)):
            return False
        if type(item) is getattr(cloud_llm, "LLMServiceError", None):
            # Fetching an already generated image can itself return 429.
            return False
        statuses = set(_statuses(item))
        if type(item) is getattr(cloud_llm, "LLMRateLimitError", None):
            if not isinstance(item.__cause__, ClientResponseError) or statuses - {429}:
                return False
            continue  # Check the generation HTTP response itself.
        if statuses == {429}:
            if item.__cause__ is None:
                return True
        elif statuses or type(item) not in (Exception, RuntimeError, HomeAssistantError):
            # Only a plain wrapper can relay a rejection without a status of its own.
            return False
    return False


def _retry_after_seconds(exc: BaseException) -> float | None:
    for item in _chain(exc):
        for candidate in (item, getattr(item, "response", None)):
            headers = getattr(candidate, "headers", None)
            if not headers:
                continue
            raw = headers.get("Retry-After") or headers.get("retry-after")
            if raw is None:
                continue
            try:
                return max(0.0, float(raw))
            except (ValueError, TypeError):
                pass
            try:
                date = parsedate_to_datetime(raw)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                continue
    return None


async def async_retry_transient(operation: Callable[[], Awaitable[T]]) -> T:
    """At most 3 rate-limit-rejected attempts; other outcomes need explicit retry."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt >= MAX_ATTEMPTS or not _transient(exc):
                raise
            exponential_delay = float(2 ** attempt)  # 2s, then 4s.
            retry_after = _retry_after_seconds(exc)
            delay = min(
                MAX_DELAY_SECONDS,
                max(exponential_delay, retry_after or 0.0),
            )
            _LOGGER.warning(
                "Transient image-provider error (%s); retry %d/%d in %.1fs",
                type(exc).__name__, attempt, MAX_ATTEMPTS - 1, delay,
            )
            await asyncio.sleep(delay)
    raise AssertionError("Unreachable: retry loop must return or raise")
