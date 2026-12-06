"""Retry only explicit rate-limit rejection, not possibly billed unknown outcomes."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import aiohttp
import pytest

from test_behavior import MockHomeAssistantError
from custom_components.activity_images import retry


class ProviderHttpError(Exception):
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = headers or {}
        super().__init__(f"HTTP failure {status}")


@pytest.fixture
def delays(monkeypatch):
    seen = []

    async def quick_sleep(seconds):
        seen.append(seconds)

    monkeypatch.setattr(retry.asyncio, "sleep", quick_sleep)
    return seen


@pytest.mark.asyncio
async def test_429_retries_twice_only_and_then_succeeds(delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        if count < 3:
            raise ProviderHttpError(429)
        return "generated"

    assert await retry.async_retry_transient(operation) == "generated"
    assert count == 3
    assert delays == [2.0, 4.0]


@pytest.mark.asyncio
async def test_429_never_attempts_fourth_time(delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        raise ProviderHttpError(429)

    with pytest.raises(ProviderHttpError):
        await retry.async_retry_transient(operation)
    assert count == 3
    assert delays == [2.0, 4.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
@pytest.mark.asyncio
async def test_permanent_http_errors_never_retry(status, delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        raise ProviderHttpError(status)

    with pytest.raises(ProviderHttpError):
        await retry.async_retry_transient(operation)
    assert count == 1
    assert not delays


@pytest.mark.parametrize("status", [500, 502, 503, 504, 599])
@pytest.mark.asyncio
async def test_server_errors_require_explicit_retry(status, delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        if count == 1:
            raise ProviderHttpError(status)
        return 123

    with pytest.raises(ProviderHttpError):
        await retry.async_retry_transient(operation)
    assert count == 1
    assert delays == []


@pytest.mark.parametrize("exception_type", [TimeoutError, ConnectionError, aiohttp.ClientConnectionError])
@pytest.mark.asyncio
async def test_timeout_and_connections_never_replay_unknown_work(exception_type, delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        if count < 3:
            raise exception_type("lost connection")
        return True

    with pytest.raises(exception_type):
        await retry.async_retry_transient(operation)
    assert count == 1
    assert delays == []


@pytest.mark.asyncio
async def test_retry_after_header_is_respected_and_bounded(delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        if count == 1:
            raise ProviderHttpError(429, {"Retry-After": "17"})
        if count == 2:
            raise ProviderHttpError(429, {"Retry-After": "900"})
        return count

    assert await retry.async_retry_transient(operation) == 3
    assert delays == [17, 120.0]


@pytest.mark.parametrize("wrapper", [RuntimeError, MockHomeAssistantError])
@pytest.mark.asyncio
async def test_wrapped_provider_error_is_recognized(wrapper, delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        if count == 1:
            try:
                raise ProviderHttpError(429, {"Retry-After": "9"})
            except ProviderHttpError as exc:
                raise wrapper("Wrapped provider error") from exc
        return count

    assert await retry.async_retry_transient(operation) == 2
    assert delays == [9]


@pytest.mark.parametrize(("error", "link", "previous"), [
    pytest.param(RuntimeError(), "__context__", ProviderHttpError(429), id="incidental-rejection"),
    pytest.param(TimeoutError(), "__cause__", ProviderHttpError(429), id="timeout"),
    pytest.param(aiohttp.ServerDisconnectedError(), "__cause__", ProviderHttpError(429), id="disconnect"),
    pytest.param(aiohttp.ClientPayloadError(), "__cause__", ProviderHttpError(429), id="incomplete-response"),
    pytest.param(ProviderHttpError(429), "__cause__", ProviderHttpError(503), id="server-error"),
    pytest.param(ProviderHttpError(429), "__cause__", asyncio.CancelledError(), id="interruption"),
])
@pytest.mark.asyncio
async def test_uncertain_outcome_is_not_a_confirmed_rejection(error, link, previous, delays):
    setattr(error, link, previous)
    provider = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await retry.async_retry_transient(provider)
    provider.assert_awaited_once_with()
    assert delays == []


@pytest.mark.asyncio
async def test_unknown_exception_is_not_retried(delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        raise RuntimeError("Something failed")

    with pytest.raises(RuntimeError):
        await retry.async_retry_transient(operation)
    assert count == 1
    assert delays == []


@pytest.mark.asyncio
async def test_cancelled_task_is_never_retried(delays):
    count = 0

    async def operation():
        nonlocal count
        count += 1
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await retry.async_retry_transient(operation)
    assert count == 1
    assert delays == []


@pytest.mark.parametrize("headers,expected", [
    ({"retry-after": "Wed, 01 Jan 2025 12:01:00 GMT"}, 60.0),
    ({"Retry-After": "Wed, 01 Jan 2025 12:01:00"}, 60.0),
    ({"Retry-After": "Wed, 01 Jan 2025 11:59:00 GMT"}, 0.0),
    ({"Retry-After": "not a valid date"}, None),
    ({"Retry-After": -5}, 0.0),
    ({"Other": "ignored"}, None),
])
def test_retry_after_formats(headers, expected, monkeypatch):
    from datetime import datetime, timezone

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 1, 1, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(retry, "datetime", FixedClock)
    assert retry._retry_after_seconds(ProviderHttpError(429, headers)) == expected


def test_response_status_and_wrapped_header():
    from types import SimpleNamespace

    outer = RuntimeError("wrapped")
    outer.response = SimpleNamespace(status_code=429, headers={"Retry-After": "7"})
    assert retry._transient(outer)
    assert retry._retry_after_seconds(outer) == 7
    outer.response.status_code = True
    assert not retry._transient(outer)
    outer.status = 429
    outer.response.status_code = 503
    assert not retry._transient(outer)


def test_exception_chain_cycle_is_bounded():
    first = RuntimeError("first")
    second = RuntimeError("second")
    first.__cause__ = second
    second.__cause__ = first
    assert list(retry._chain(first)) == [first, second]
    assert not retry._transient(first)
