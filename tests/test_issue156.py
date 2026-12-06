"""Regression tests for Issue #156: generator entry race condition.

If a client disconnects before ``_stream_response`` begins iterating
``body_iterator``, the generator's ``finally`` block never executes.

The race is masked under stock uvicorn, whose ``http.response.start`` send
resolves to a synchronous ``transport.write()`` with no event-loop yield.
Any send that does yield -- the issue's ``SlowSendMiddleware``, a custom
middleware, or an alternative ASGI server -- lets
``_listen_for_disconnect`` cancel the task group while the initial send is
still in flight, i.e. before the first ``__anext__()`` on the body
iterator. A never-entered async generator has not registered its
``try``/``finally`` blocks, and a plain ``aclose()`` on it is a no-op, so
cleanup (releasing DB connections, locks, subscriptions, ...) silently
never ran.

The fix closes the body iterator when the initial send is interrupted,
entering it first so its ``finally`` block executes.
"""

import anyio
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from sse_starlette.sse import EventSourceResponse

# A regression would hang here, so fail fast instead of blocking the suite.
TIMEOUT = 5

HTTP_SCOPE = {"type": "http", "method": "GET", "headers": []}


def _slow_start_send(delay=0.3):
    """A send that yields on ``http.response.start``, like SlowSendMiddleware."""

    async def send(message):
        if message["type"] == "http.response.start":
            await anyio.sleep(delay)

    return send


async def _disconnect_receive():
    return {"type": "http.disconnect"}


@pytest.mark.anyio
async def test_disconnect_whenStartSendYields_thenGeneratorFinallyRuns():
    """The issue's race: disconnect lands during the initial send."""
    events = []

    async def event_publisher():
        try:
            events.append("entered")
            yield {"data": "first event"}
            await anyio.sleep_forever()
        finally:
            events.append("finally ran")

    publisher = event_publisher()
    response = EventSourceResponse(publisher, ping=0)

    with anyio.fail_after(TIMEOUT):
        await response(HTTP_SCOPE, _disconnect_receive, _slow_start_send())

    assert events == ["entered", "finally ran"]


@pytest.mark.anyio
async def test_disconnect_whenStartSendYieldsThroughMiddleware_thenFinallyRuns():
    """End to end through a Starlette app wrapped in SlowSendMiddleware."""

    class SlowSendMiddleware:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            async def slow_send(message):
                if message["type"] == "http.response.start":
                    await anyio.sleep(0.3)
                await send(message)

            await self.app(scope, receive, slow_send)

    events = []

    async def sse_endpoint(request):
        async def event_publisher():
            try:
                yield {"data": "first event"}
                await anyio.sleep_forever()
            finally:
                events.append("finally ran")

        return EventSourceResponse(event_publisher(), ping=0)

    app = SlowSendMiddleware(Starlette(routes=[Route("/sse", sse_endpoint)]))
    scope = {**HTTP_SCOPE, "path": "/sse", "raw_path": b"/sse", "query_string": b""}

    async def send(message):
        pass

    with anyio.fail_after(TIMEOUT):
        await app(scope, _disconnect_receive, send)

    assert events == ["finally ran"]


@pytest.mark.anyio
async def test_startSend_whenItFails_thenGeneratorFinallyRunsAndErrorPropagates():
    events = []
    send_error = OSError("connection closed")

    async def event_publisher():
        try:
            yield {"data": "first event"}
        finally:
            events.append("finally ran")

    response = EventSourceResponse(event_publisher(), ping=0)

    async def send(message):
        if message["type"] == "http.response.start":
            raise send_error

    async def receive():
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        with pytest.raises(OSError) as exc_info:
            await response(HTTP_SCOPE, receive, send)

    assert exc_info.value is send_error
    assert events == ["finally ran"]


@pytest.mark.anyio
async def test_disconnect_whenGeneratorBlocksBeforeFirstYield_thenCleanupRuns():
    """Entering a generator stuck before its first yield is bounded by
    ``cleanup_timeout`` (Issue #217's deadline): the deadline cancels the
    entry, which throws into the generator and runs its ``finally``."""
    events = []

    async def event_publisher():
        try:
            await anyio.sleep_forever()
            yield {"data": "never"}  # pragma: no cover
        finally:
            events.append("finally ran")

    response = EventSourceResponse(event_publisher(), ping=0, cleanup_timeout=0.05)

    with anyio.fail_after(TIMEOUT):
        await response(HTTP_SCOPE, _disconnect_receive, _slow_start_send())

    assert events == ["finally ran"]


@pytest.mark.anyio
async def test_disconnect_whenStartSendYields_thenCustomIteratorIsClosed():
    """Custom async iterators (no generator body) get their ``aclose()``."""
    events = []

    class CustomStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return {"data": "first event"}

        async def aclose(self):
            events.append("aclose called")

    response = EventSourceResponse(CustomStream(), ping=0)

    with anyio.fail_after(TIMEOUT):
        await response(HTTP_SCOPE, _disconnect_receive, _slow_start_send())

    assert events == ["aclose called"]


@pytest.mark.anyio
async def test_stream_whenStartSendSucceeds_thenFirstEventIsNotDiscarded():
    """The entry-on-cleanup must not leak into the normal path: when the
    initial send succeeds, every event is delivered, in order."""
    events = []

    async def event_publisher():
        try:
            yield {"data": "one"}
            yield {"data": "two"}
        finally:
            events.append("finally ran")

    response = EventSourceResponse(event_publisher(), ping=0)
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(HTTP_SCOPE, receive, send)

    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message["type"] == "http.response.body"
    )
    assert b"data: one" in body
    assert b"data: two" in body
    assert events == ["finally ran"]
