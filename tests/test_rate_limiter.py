"""The process-wide database throttle, and the client that uses it.

The invariant is a ceiling, not an average: two Turso requests per second for
the whole process, no matter how many workers are running.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app.engine.config import Settings
from app.engine.store import IndexStore, PageDocument

from app.libsql_http import (
    retry_after_seconds,
    DatabaseUnavailable,
    LibsqlError,
    ProcessRateLimiter,
    TursoHttpClient,
    encode_arg,
    rewrite_scheme,
)


async def test_limiter_enforces_the_interval_between_calls():
    limiter = ProcessRateLimiter(interval_seconds=0.05)

    started = time.monotonic()
    for _ in range(3):
        await limiter.acquire()
    elapsed = time.monotonic() - started

    # Two gaps of 0.05s; allow scheduling slop but not a free pass.
    assert elapsed >= 0.08
    assert limiter.calls == 3


async def test_limiter_serialises_concurrent_callers():
    limiter = ProcessRateLimiter(interval_seconds=0.05)
    started = time.monotonic()

    await asyncio.gather(*(limiter.acquire() for _ in range(4)))
    elapsed = time.monotonic() - started

    assert elapsed >= 0.13
    assert limiter.calls == 4


async def test_limiter_default_is_two_requests_per_second():
    limiter = ProcessRateLimiter()
    assert limiter.interval_seconds == 0.5


def test_runtime_settings_use_a_twenty_requests_per_second_default():
    settings = Settings(_env_file=None, environment="test")
    assert settings.libsql_min_interval_seconds == 0.05


def test_limiter_rejects_a_negative_interval():
    with pytest.raises(ValueError):
        ProcessRateLimiter(interval_seconds=-1)


def test_libsql_scheme_is_rewritten_to_https():
    assert rewrite_scheme("libsql://db.turso.io") == "https://db.turso.io"
    assert rewrite_scheme("wss://db.turso.io") == "https://db.turso.io"
    assert rewrite_scheme("ws://db.turso.io") == "http://db.turso.io"
    assert rewrite_scheme("https://db.turso.io") == "https://db.turso.io"


def test_arguments_are_encoded_as_typed_hrana_values():
    """integer is a decimal string; float is a JSON number. Not interchangeable."""
    assert encode_arg(None) == {"type": "null"}
    assert encode_arg(7) == {"type": "integer", "value": "7"}
    assert encode_arg(1.5) == {"type": "float", "value": 1.5}
    assert encode_arg("x") == {"type": "text", "value": "x"}


def test_a_float_is_never_encoded_as_a_string():
    """Turso rejects `"0.999"` for an f64 with HTTP 400, so this must not regress."""
    encoded = encode_arg(0.999)

    assert encoded == {"type": "float", "value": 0.999}
    assert not isinstance(encoded["value"], str)


def test_a_decimal_is_encoded_as_a_float():
    from decimal import Decimal

    assert encode_arg(Decimal("0.999")) == {"type": "float", "value": 0.999}


def _pipeline_response(rows: list[int] | None = None) -> dict:
    return {
        "results": [
            {
                "type": "ok",
                "response": {
                    "type": "execute",
                    "result": {
                        "cols": [{"name": "n"}],
                        "rows": [[{"type": "integer", "value": str(value)}] for value in rows or []],
                        "affected_row_count": len(rows or []),
                    },
                },
            }
        ]
    }


async def test_client_posts_to_the_pipeline_endpoint_with_a_bearer_token():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=_pipeline_response([3]))

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "secret-token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await client.execute("SELECT COUNT(*) FROM pages")
    finally:
        await client.close()

    assert seen["url"] == "https://db.turso.io/v2/pipeline"
    assert seen["auth"] == "Bearer secret-token"
    assert result.scalar() == 3


async def test_client_raises_when_a_step_failed_despite_http_200():
    """Turso answers 200 with a per-step error; that must not read as success."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "type": "error",
                        "error": {
                            "message": "SQLITE_CONSTRAINT: UNIQUE constraint failed: sites.domain"
                        },
                    }
                ]
            },
        )

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(LibsqlError) as raised:
            await client.execute("INSERT INTO sites (domain) VALUES (?)", ("x",))
    finally:
        await client.close()

    message = str(raised.value)
    assert "UNIQUE constraint failed" in message
    assert "INSERT INTO sites" in message


async def test_client_reports_an_unreachable_database_as_unavailable():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(DatabaseUnavailable):
            await client.execute("SELECT 1")
    finally:
        await client.close()


async def test_client_goes_through_the_limiter():
    limiter = ProcessRateLimiter(interval_seconds=0.05)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_pipeline_response([1]))

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=limiter,
        transport=httpx.MockTransport(handler),
    )
    started = time.monotonic()
    try:
        await client.execute("SELECT 1")
        await client.execute("SELECT 1")
        await client.execute("SELECT 1")
    finally:
        await client.close()

    assert limiter.calls == 3
    assert time.monotonic() - started >= 0.08


async def test_a_page_write_sends_quality_score_as_a_json_number():
    """The whole point: the bytes on the wire, not just `encode_arg`.

    `quality_score` is a REAL column. If it reaches Turso as the string
    "0.999" the pipeline is rejected with HTTP 400 and no page is ever
    stored, so this asserts the serialised request body.
    """
    captured: dict[str, object] = {}
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        bodies.append(captured["body"])
        count = len(captured["body"]["requests"])
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "n"}],
                                "rows": [[{"type": "integer", "value": "1"}]],
                                "affected_row_count": 1,
                            },
                        },
                    }
                    for _ in range(count)
                ]
            },
        )

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        store = IndexStore(client)
        await store.persist_batch(
            [
                PageDocument(
                    url="https://karnataka.gov.in/",
                    domain="karnataka.gov.in",
                    title="Karnataka State Portal",
                    description="Official portal.",
                    body_text="Karnataka is a state in south western India.",
                    quality_score=0.999,
                    digest="digest-1",
                )
            ]
        )
    finally:
        await client.close()

    # The batch is one request; the totals are read afterwards, in another. The
    # write is the body that opens with BEGIN IMMEDIATE.
    batch = next(
        body
        for body in bodies
        if body["requests"] and "BEGIN IMMEDIATE" in body["requests"][0]["stmt"]["sql"]
    )
    requests = batch["requests"]
    # 0 BEGIN, 1 synchronous_commit, 2 sites, 3 pages, ...
    page_args = next(
        request["stmt"]["args"]
        for request in requests
        if "INSERT INTO pages" in request["stmt"]["sql"]
    )

    assert page_args[5] == {"type": "float", "value": 0.999}

    for index, arg in enumerate(page_args):
        if arg.get("type") == "float":
            assert isinstance(arg["value"], float), f"arg {index} sent a float as a string"


# ---------------------------------------------------------------------------
# 429 handling
# ---------------------------------------------------------------------------


async def test_a_throttled_request_is_retried_once():
    """A 429 is throttling, not a failed batch."""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "n"}],
                                "rows": [[{"type": "integer", "value": "1"}]],
                                "affected_row_count": 1,
                            },
                        },
                    }
                ]
            },
        )

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        results = await client.execute("SELECT 1")
    finally:
        await client.close()

    assert calls["n"] == 2
    assert int(results.scalar(0)) == 1


async def test_a_persistent_429_still_raises_after_one_retry():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "0"}, text="still throttled")

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(DatabaseUnavailable):
            await client.execute("SELECT 1")
    finally:
        await client.close()


def test_retry_after_is_parsed_and_capped():
    class _Response:
        def __init__(self, value):
            self.headers = {"Retry-After": value} if value is not None else {}

    assert retry_after_seconds(_Response("3")) == 3.0
    assert retry_after_seconds(_Response(None)) == 1.0
    assert retry_after_seconds(_Response("999")) == 10.0
    assert retry_after_seconds(_Response("Wed, 21 Oct 2026 07:28:00 GMT")) == 1.0


# ---------------------------------------------------------------------------
# Transient network retries
# ---------------------------------------------------------------------------


async def test_a_connect_timeout_is_retried_then_raises(monkeypatch):
    import app.libsql_http as module

    monkeypatch.setattr(module, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectTimeout("mock connect timeout")

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(DatabaseUnavailable) as exc_info:
            await client.execute("SELECT 1")
    finally:
        await client.close()

    assert calls["n"] == module.TRANSIENT_RETRY_ATTEMPTS
    assert "after 3 attempts" in str(exc_info.value)


async def test_a_transient_failure_recovers_without_raising(monkeypatch):
    import app.libsql_http as module

    monkeypatch.setattr(module, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("blip")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "n"}],
                                "rows": [[{"type": "integer", "value": "7"}]],
                                "affected_row_count": 1,
                            },
                        },
                    }
                ]
            },
        )

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await client.execute("SELECT 1")
    finally:
        await client.close()

    assert calls["n"] == 2
    assert int(result.scalar(0)) == 7


async def test_an_http_error_status_is_not_retried():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(DatabaseUnavailable):
            await client.execute("SELECT 1")
    finally:
        await client.close()

    assert calls["n"] == 1, "a 400 will not fix itself"


def test_connect_and_read_timeouts_are_configured_separately():
    client = TursoHttpClient(
        "libsql://db.turso.io",
        "token",
        limiter=ProcessRateLimiter(0.0),
        connect_timeout=3.0,
        read_timeout=9.0,
    )
    timeout = client._client.timeout
    assert timeout.connect == 3.0
    assert timeout.read == 9.0
