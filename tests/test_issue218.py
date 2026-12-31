"""Regression test for Issue #218: EventSourceResponse streams forever on HEAD.

Problem: Starlette adds ``HEAD`` to every GET route, so an SSE endpoint also
answers HEAD. ``EventSourceResponse`` has no HEAD handling: it sends the
headers and starts the stream, the ASGI server discards the body bytes but
still waits for ``more_body=False``, and the stream only sends that once the
generator ends. The response therefore never completes.

Two consequences:

1. The connection is stuck for good. A keep-alive client or reverse proxy
   that reuses it hangs on its next request. nginx does this: it returns a
   HEAD's upstream connection to its pool as soon as the headers arrive.
2. The handler and the socket leak. If a follow-up request is waiting on
   that connection, the server pauses reading and never sees the client
   close, so the handler, its session and the socket stay alive.

The fix answers HEAD with the headers and an empty body, without opening the
stream, matching Starlette's ``FileResponse``.
"""

from __future__ import annotations

import anyio
import httpx2 as httpx
import pytest
from httpx2 import ASGITransport
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.routing import Route

from sse_starlette import EventSourceResponse
from sse_starlette.sse import SendTimeoutError

# A regression would hang here, so fail fast instead of blocking the suite.
TIMEOUT = 5


def _http_scope(method: str) -> dict:
    """Build a minimal ASGI HTTP scope."""
    return {
        "type": "http",
        "method": method,
        "headers": [],
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 5000),
        "root_path": "",
        "http_version": "1.1",
    }


async def test_head_whenCalled_thenResponseCompletesWithoutStreaming():
    """A HEAD request must complete instead of streaming forever."""
    started = False

    async def generator():
        nonlocal started
        started = True
        while True:
            yield {"data": "never"}
            await anyio.sleep(0.01)

    response = EventSourceResponse(generator())

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never awaited, the stream must not start
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("HEAD"), receive, send)

    types = [m["type"] for m in sent]
    assert types == ["http.response.start", "http.response.body"], types

    body = sent[-1]
    assert body["body"] == b""
    assert body["more_body"] is False, "the response must be complete"

    assert started is False, "HEAD must not start the event stream"


async def test_head_whenMethodIsLowercase_thenResponseCompletesWithoutStreaming():
    """ASGI servers send uppercase methods, but a lowercase one must not stream."""
    started = False

    async def generator():
        nonlocal started
        started = True
        while True:
            yield {"data": "never"}
            await anyio.sleep(0.01)

    response = EventSourceResponse(generator())

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never awaited, the stream must not start
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("head"), receive, send)

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[-1]["more_body"] is False
    assert started is False, "HEAD must not start the event stream"


async def test_head_whenContentIsSyncIterator_thenIteratorIsNotConsumed():
    """Sync content is wrapped in a threadpool iterator; HEAD must not pull from it."""
    pulled = False

    def generator():
        nonlocal pulled
        pulled = True
        while True:
            yield {"data": "never"}

    response = EventSourceResponse(generator())

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never awaited, the stream must not start
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("HEAD"), receive, send)

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[-1]["more_body"] is False
    assert pulled is False, "HEAD must not consume the sync iterator"


async def test_head_whenDataSenderCallableIsSet_thenItIsNotStarted():
    """data_sender_callable feeds the stream, so HEAD must not start it."""
    started = False

    async def data_sender():
        nonlocal started
        started = True

    async def generator():  # pragma: no cover - never iterated on HEAD
        yield {"data": "never"}

    response = EventSourceResponse(generator(), data_sender_callable=data_sender)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never awaited, the stream must not start
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("HEAD"), receive, send)

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert started is False, "HEAD must not start data_sender_callable"


async def test_head_whenCalled_thenHeadersMatchTheStreamedResponse():
    """HEAD must return the headers a GET would return."""

    async def generator():
        yield {"data": "hello"}

    response = EventSourceResponse(generator())

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("HEAD"), receive, send)

    start = sent[0]
    assert start["status"] == 200

    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-store"


async def test_head_whenBackgroundTaskIsSet_thenBackgroundTaskRunsAfterFinalFrame():
    """The background task must still run, as it does for Starlette's responses,
    and only after the response is complete.

    The generator never ends, so on the unfixed code the response never
    completes and the background task never runs.
    """
    sent: list[dict] = []
    last_message_seen_by_background: dict | None = None

    async def on_complete():
        nonlocal last_message_seen_by_background
        last_message_seen_by_background = sent[-1]

    async def generator():
        while True:
            yield {"data": "never"}
            await anyio.sleep(0.01)

    response = EventSourceResponse(generator(), background=BackgroundTask(on_complete))

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("HEAD"), receive, send)

    assert last_message_seen_by_background == {
        "type": "http.response.body",
        "body": b"",
        "more_body": False,
    }, "the background task must run after the final frame"


@pytest.mark.parametrize(
    "failing_message_type", ["http.response.start", "http.response.body"]
)
async def test_head_whenSendFails_thenErrorPropagatesWithoutBackgroundTask(
    failing_message_type,
):
    """A failed send must surface, and the background task must not run,
    matching the GET path where a task-group error skips the background task.
    """
    background_ran = False

    async def on_complete():
        nonlocal background_ran
        background_ran = True

    async def generator():  # pragma: no cover - never iterated on HEAD
        yield {"data": "never"}

    response = EventSourceResponse(generator(), background=BackgroundTask(on_complete))

    async def send(message):
        if message["type"] == failing_message_type:
            raise RuntimeError("send failed")

    async def receive():  # pragma: no cover
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        with pytest.raises(RuntimeError, match="send failed"):
            await response(_http_scope("HEAD"), receive, send)

    assert background_ran is False


@pytest.mark.parametrize(
    "stalling_message_type", ["http.response.start", "http.response.body"]
)
async def test_head_whenSendStallsBeyondSendTimeout_thenRaisesSendTimeoutError(
    stalling_message_type,
):
    """send_timeout applies to HEAD as it does to the streamed response."""

    async def generator():  # pragma: no cover - never iterated on HEAD
        yield {"data": "never"}

    response = EventSourceResponse(generator(), send_timeout=0.1)

    async def send(message):
        if message["type"] == stalling_message_type:
            await anyio.sleep_forever()

    async def receive():  # pragma: no cover
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        with pytest.raises(SendTimeoutError):
            await response(_http_scope("HEAD"), receive, send)


async def test_head_whenBodyIsMemoryStream_thenProducerSeesClosedReceiver():
    sender, receiver = anyio.create_memory_object_stream(1)
    response = EventSourceResponse(receiver)

    async def send(message):
        pass

    async def receive():  # pragma: no cover
        pytest.fail("HEAD must not listen for events")

    async with sender, receiver:
        await response(_http_scope("HEAD"), receive, send)
        with pytest.raises(anyio.BrokenResourceError):
            sender.send_nowait("no reader")


@pytest.mark.parametrize("failure", [None, "http.response.start", "http.response.body"])
async def test_head_whenContentIsSync_thenCloseWithoutIterating(failure):
    closed = []

    class Content:
        def __iter__(self):
            pytest.fail("HEAD must not enter the iterator")

        def close(self):
            closed.append(True)

    async def send(message):
        if message["type"] == failure:
            raise OSError("send failed")

    async def receive():  # pragma: no cover
        pytest.fail("HEAD must not listen for events")

    response = EventSourceResponse(Content())
    if failure is None:
        await response(_http_scope("HEAD"), receive, send)
    else:
        with pytest.raises(OSError, match="send failed"):
            await response(_http_scope("HEAD"), receive, send)
    assert closed == [True]


async def test_get_whenCalled_thenStreamIsUnaffected():
    """The HEAD short-circuit must not change GET behaviour."""

    async def generator():
        yield {"data": "one"}
        yield {"data": "two"}

    response = EventSourceResponse(generator(), ping=0.05)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        await anyio.sleep_forever()

    with anyio.fail_after(TIMEOUT):
        await response(_http_scope("GET"), receive, send)

    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    assert b"data: one" in body
    assert b"data: two" in body


async def test_head_overHttp_whenRequested_thenTheResponseCompletes():
    """End to end through Starlette: a HEAD must not hang the request."""

    async def events(request):
        async def generator():
            i = 0
            while True:
                i += 1
                yield {"data": str(i)}
                await anyio.sleep(0.01)

        return EventSourceResponse(generator())

    app = Starlette(routes=[Route("/events", events)])

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost:8000"
    ) as client:
        with anyio.fail_after(TIMEOUT):
            response = await client.head("/events")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.content == b""
