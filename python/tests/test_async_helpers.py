"""The async client's own code paths offline: pagination, the wait helpers and a retry that succeeds.

The sync client's twins of these tests are in test_client.py and test_site_crawl.py.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import Recorder, make_async_client

from scrawl import APIConnectionError, RateLimitError


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The client's pauses, recorded instead of slept."""
    pauses: list[float] = []

    async def record(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr("scrawl._client.asyncio.sleep", record)
    return pauses


def _answers(*bodies: dict[str, Any]) -> Recorder:
    return Recorder(*(httpx.Response(200, json=body) for body in bodies))


async def test_paginate_follows_cursors_to_the_end() -> None:
    rec = _answers({"versions": [{"version_id": "a"}, {"version_id": "b"}], "next_cursor": "c1"},
                   {"versions": [], "next_cursor": "c2"}, {"versions": [{"version_id": "c"}], "next_cursor": None})
    async with make_async_client(rec) as client:
        found = [version.version_id async for version in client.paginate(client.list_versions, "d1", limit=2)]
    assert found == ["a", "b", "c"]
    assert [dict(r.url.params) for r in rec.requests] == [
        {"limit": "2"}, {"limit": "2", "cursor": "c1"}, {"limit": "2", "cursor": "c2"}]


@pytest.mark.parametrize(("helper", "path", "waiting", "done"), [
    ("wait_for_scrape", "/v1/scrape/x1/content", {"status": "pending"}, {"status": "completed"}),
    ("wait_for_scrape", "/v1/scrape/x1/content", {"status": "pending"}, {"status": "failed"}),
    ("wait_for_batch", "/v1/scrape/batch/x1", {"status": "pending"}, {"status": "completed"}),
    ("wait_for_site_crawl", "/v1/site-crawls/x1", {"status": "running", "done": False},
     {"status": "completed", "done": True}),
])
async def test_a_wait_helper_asks_until_the_work_is_done(helper: str, path: str, waiting: dict, done: dict) -> None:
    rec = _answers(waiting, waiting, done)
    async with make_async_client(rec) as client:
        result = await getattr(client, helper)("x1", timeout=100)
    assert result == done and [r.url.path for r in rec.requests] == [path] * 3
    assert all(1 <= int(r.url.params["wait_seconds"]) <= 60 for r in rec.requests)     # the server waits, not a tight loop
    rec = _answers(waiting, done)
    async with make_async_client(rec) as client:
        assert await getattr(client, helper)("x1", timeout=0) == waiting                # the latest state, no error
    assert len(rec.requests) == 1


async def test_wait_for_scrape_keeps_the_browser_guard() -> None:
    rec = _answers({"status": "pending", "engine": "browser"}, {"status": "completed", "engine": "browser"})
    async with make_async_client(rec) as client:
        assert (await client.wait_for_scrape("j1", engine="browser")).engine == "browser"


async def test_a_retry_that_succeeds_returns_the_result(slept: list[float]) -> None:
    replies: list[Any] = [httpx.ConnectError("reset"),
                          httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "rate_limited"}}),
                          httpx.Response(200, json={"job_id": "j1", "status": "completed"})]
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async with make_async_client(handler) as client:
        assert (await client.scrape("https://e.example")).status == "completed"
    assert len(sent) == 3 and len({r.headers["Idempotency-Key"] for r in sent}) == 1
    assert sent[0].content == sent[2].content
    assert 0.5 <= slept[0] <= 0.75 and slept[1] == 7.0


async def test_retries_end_at_the_limit_and_a_plain_post_has_none(slept: list[float]) -> None:
    limited = Recorder(*(httpx.Response(429, json={"error": {"code": "rate_limited"}}) for _ in range(5)))
    async with make_async_client(limited) as client:
        with pytest.raises(RateLimitError):
            await client.get_job("j1")
    assert len(limited.requests) == 3 and len(slept) == 2

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with make_async_client(refuse) as client:
        with pytest.raises(APIConnectionError):
            await client.ask("why?")
    assert len(slept) == 2
